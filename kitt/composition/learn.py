"""Offline coding probes assembled from the normal turn and sandbox pipeline."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time

from kitt.composition.turn import build_turn_processor
from kitt.core.agent_runtime import install_agent_engineering
from kitt.core.autonomy_policy import AutonomyPolicy
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_events import ToolStarted, ToolCompleted, TurnCompleted
from kitt.domain.redaction import redact
from kitt.domain.tokens import TokenCounter
from kitt.evidence.ledger import EventLedger
from kitt.history.database import HistoryDatabase
from kitt.history.service import HistoryService
from kitt.runtime.operations import OPERATION_SPECS
from kitt.security.workspace_fs import WorkspaceFileSystem
from kitt.security.private_state import workspace_state_dir


def _coding_tool_observations(events, wall_ms: float) -> list[dict]:
    """Retain bounded, body-free host action timings from a disposable trial."""
    # Only host-known identifiers, never model-supplied command text or paths.
    known = OPERATION_SPECS.keys() | {
        "read_file", "list_files", "search", "repository_map", "write_file",
        "apply_patch", "run_command", "python_compute", "kitt_runtime",
    }
    began = {}
    observations = []
    for event, elapsed_ms in events:
        if isinstance(event, ToolStarted):
            operation = event.args.get("operation") if event.tool_name == "kitt_runtime" else event.tool_name
            if not isinstance(operation, str) or operation not in known:
                operation = "other"
            if len(observations) + len(began) < 16:
                began[event.call_id] = (operation, elapsed_ms)
        elif isinstance(event, ToolCompleted) and event.call_id in began:
            operation, start_ms = began.pop(event.call_id)
            metadata = event.metadata or {}
            status = (
                "cancelled" if metadata.get("cancelled") is True else
                "timeout" if metadata.get("timed_out") is True else
                "ok" if event.success else "failed"
            )
            code = metadata.get("returncode")
            observations.append({
                "operation": operation, "status": status,
                "wall_ms": round(max(0.0, elapsed_ms - start_ms), 2),
                "returncode": code if type(code) is int else None,
            })
    for operation, start_ms in began.values():
        observations.append({
            "operation": operation, "status": "incomplete",
            "wall_ms": round(max(0.0, wall_ms - start_ms), 2),
            "returncode": None,
        })
    return observations


def run_coding_trial(client, fixture: dict[str, str], task: str, harness: str, *, verify_before_final: bool = False) -> dict:
    """Run one bounded Python/unittest trial; caller owns the two-arm comparison."""
    if (not isinstance(fixture, dict) or not 2 <= len(fixture) <= 16
            or any(not isinstance(path, str) or not isinstance(text, str)
                   or len(path) > 128 or len(text.encode("utf-8")) > 16000
                   for path, text in fixture.items())
            or sum(len(text.encode("utf-8")) for text in fixture.values()) > 32000):
        raise ValueError("Coding fixture must contain 2..16 bounded Python files (32KB total)")
    if client.retry_policy.config.max_retries != 0:
        raise ValueError("Coding probes require provider retries disabled")
    with tempfile.TemporaryDirectory(prefix="kitt-learn-trial-") as temporary, ExitStack() as cleanup:
        root = Path(temporary)
        cleanup.callback(shutil.rmtree, workspace_state_dir(root))
        fs = WorkspaceFileSystem(root)
        normalized = {}
        for path, content in fixture.items():
            relative = fs.relative(path)
            if relative != path or not path.endswith(".py") or relative in normalized:
                raise ValueError("Coding fixture paths must be canonical relative Python paths")
            normalized[relative] = content
            target = fs.absolute_lexical(relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        tests = {path: text for path, text in normalized.items() if Path(path).name.startswith("test_")}
        if not tests:
            raise ValueError("Coding probes require unchanged test_*.py unittest files")
        profile = asdict(client.profile)
        (root / ".kitt-router.json").write_text(json.dumps({
            "profiles": {"context": profile, "execute": profile},
            "routing": {route: "execute" for route in (
                "context-gather", "summarize", "code-generation", "code-edit", "validate-diff", "learn", "chat")},
        }), encoding="utf-8")
        db = HistoryDatabase(str(root), in_memory=True)
        cleanup.callback(db.close)
        history = HistoryService(str(root), db=db, persistence_enabled=False)
        conversation = history.new_conversation()
        processor = build_turn_processor(str(root), context_client=client, execution_client=client,
            history_service=history, config=RuntimeConfig(persistence_enabled=False, semantic_mode="local",
                autonomous_shell_network=False, max_model_calls_per_turn=6, max_tool_calls_per_turn=8, max_turn_duration_seconds=600,
                provider_failover_enabled=False, max_output_limit_recoveries=0))
        cleanup.callback(processor.registry.close)
        cleanup.callback(processor.close)
        runner = processor.registry.process_runner
        if not runner.sandbox.is_strong_available("workspace-write"):
            raise RuntimeError("Coding probe requires a functional strong OS sandbox")
        # Same-size edits within one second must not reuse timestamp-based pyc.
        cache = cleanup.enter_context(tempfile.TemporaryDirectory(prefix="kitt-learn-cache-"))
        argv = [sys.executable, "-B", "-X", f"pycache_prefix={cache}", "-m", "unittest", "discover", "-v"]
        initial = runner.run(argv, timeout_seconds=30, cwd=root,
            sandbox_profile="workspace-write", require_strong_sandbox=True)
        def test_count(result):
            match = re.search(r"Ran ([1-9][0-9]*) tests? in", result.stderr + result.stdout)
            return int(match[1]) if match else 0
        if (initial.returncode == 0 or initial.timed_out or initial.cancelled
                or not initial.sandbox_strong or not test_count(initial)):
            raise ValueError("Coding fixture must start with failing, discoverable unittest tests in the sandbox")
        processor.registry.policy.autonomy = AutonomyPolicy.preset("autonomous")
        processor.event_ledger = EventLedger(db)
        install_agent_engineering(processor, processor.registry)
        prompt = (f"Implement the following coding task in this disposable fixture.\n{task}\n\n"
                  f"Harness guidance:\n{harness}\n\nKeep test files unchanged. "
                  "The host will run the unchanged unittest tests after completion. "
                  "Do not run test commands yourself.")
        command = TurnCommand(conversation["id"], prompt)
        # Optional experiment arm: use the exact same operator-owned fixture
        # checks before accepting a final response, rather than only scoring
        # the already-completed turn. Never execute model-supplied commands.
        validation_runs = 0
        completion_checks = 0
        # Initial tests already failed on the original fixture. Reuse that
        # authoritative observation only for the exact same file snapshot.
        last_validation = initial
        last_snapshot = hashlib.sha256(json.dumps(normalized, sort_keys=True).encode()).hexdigest()

        def read_fixture_contents():
            contents = {}
            for path in normalized:
                try:
                    contents[path] = fs.read_text(path, max_bytes=16000, errors="strict")[0]
                except (OSError, ValueError):
                    # A removed, oversized, non-UTF-8 or unsafe file is an
                    # invalid fixture result, not a reason to abort reporting.
                    continue
            return contents

        def fixture_snapshot():
            actual = set()
            for path in root.rglob("*.py"):
                actual.add(path.relative_to(root).as_posix())
                if len(actual) > 16:
                    break
            if actual != set(normalized):
                return None
            contents = read_fixture_contents()
            if contents.keys() != normalized.keys() or any(contents[path] != text for path, text in tests.items()):
                return None
            return hashlib.sha256(json.dumps(contents, sort_keys=True).encode()).hexdigest()

        def completion_check(cmd):
            nonlocal validation_runs, completion_checks, last_validation, last_snapshot
            completion_checks += 1
            snapshot = fixture_snapshot()
            if snapshot is None:
                return "Immutable test files or fixture layout changed. Restore them."
            if snapshot != last_snapshot or last_validation is None:
                budget = processor.execution_budgets[cmd.turn_id]
                budget.reserve_tool_call(stage="completion-validation")
                timeout = min(30, budget.remaining_duration_ms() // 1000)
                if timeout <= 0:
                    return "Validation time budget exhausted."
                last_validation = runner.run(argv, timeout_seconds=timeout, cwd=root,
                    sandbox_profile="workspace-write", require_strong_sandbox=True,
                    cancellation=processor.cancellation_registry.token(cmd.turn_id))
                validation_runs += 1
                last_snapshot = snapshot
                budget.check()
            result = last_validation
            if (result.returncode == 0 and result.sandbox_strong and not result.timed_out
                    and not result.cancelled and test_count(result) == test_count(initial)
                    and fixture_snapshot() == snapshot):
                return None
            return redact((result.stderr + "\n" + result.stdout)[-1600:]) or "Tests did not pass."

        if verify_before_final:
            processor._host_completion_check = completion_check
        started = time.perf_counter()
        events = []
        tool_events = []
        for event in processor.run_turn(command):
            events.append(event)
            if isinstance(event, (ToolStarted, ToolCompleted)):
                tool_events.append((event, (time.perf_counter() - started) * 1000.0))
        duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
        tool_observations = _coding_tool_observations(tool_events, duration_ms)
        ledger_events = processor.event_ledger.events(conversation["id"], limit=10000)
        requests = [event.payload for event in ledger_events
                    if event.event_type == "ModelRequestPrepared"]
        final_contents = read_fixture_contents()
        unchanged_tests = all(final_contents.get(path) == text for path, text in tests.items())
        actual_paths = set()
        for path in root.rglob("*.py"):
            actual_paths.add(path.relative_to(root).as_posix())
            if len(actual_paths) > 16:
                break
        unchanged_layout = actual_paths == set(normalized)
        validation = None
        final_snapshot = fixture_snapshot() if unchanged_tests and unchanged_layout else None
        if final_snapshot is not None and events and isinstance(events[-1], TurnCompleted):
            validation = runner.run(argv,
                timeout_seconds=30, cwd=root, sandbox_profile="workspace-write", require_strong_sandbox=True)
        verified_wall_ms = round((time.perf_counter() - started) * 1000.0, 2)
        passed = bool(validation and validation.returncode == 0 and validation.sandbox_strong
                      and not validation.timed_out and not validation.cancelled
                      and test_count(validation) == test_count(initial)
                      and fixture_snapshot() == final_snapshot)
        changed = {path: text for path, text in final_contents.items() if path not in tests}
        budget = processor.execution_budget_snapshots[command.turn_id]
        cache_events = [e.payload for e in ledger_events if e.event_type == "ContextCacheObserved"]
        def _sum_measured(key: str):
            vals = [p[key] for p in cache_events if type(p.get(key)) is int and p[key] >= 0]
            return sum(vals) if vals else None
        # Keep partial totals available for diagnostics, but never certify them
        # as measured totals when a provider did not report every request.
        count = budget["usage"]["direct_model_calls"]
        complete_usage = bool(count and len(cache_events) == count
            and all(type(p.get(key)) is int and p[key] >= 0 for p in cache_events
                    for key in ("prompt_tokens", "completion_tokens")))
        started_ops = {e.call_id: (e.args.get("operation") if e.tool_name == "kitt_runtime" else e.tool_name)
                       for e in events if type(e).__name__ == "ToolStarted"}
        completed = [e for e in events if type(e).__name__ == "ToolCompleted"]
        read_ops = {"repo.read", "repo.list", "repo.search", "repo.batch_read", "read_file", "list_files", "search"}
        write_ops = {"repo.write_file", "patch.apply", "write_file", "apply_patch"}
        policy_markers = ("policyengine", "path scope", "capability", "unauthorized", "workspace write refused", "symlink")
        policy_violations = sum(
            1 for e in completed if not e.success and any(m in str(e.error or "").lower() for m in policy_markers)
        )
        rejected_shell = [e.payload for e in ledger_events if e.event_type == "ShellActionRejected"]
        hallucinations = sum(1 for p in rejected_shell if p.get("error_category") in {"unknown_command", "invalid_flag"})
        terminal_err = redact(str(getattr(events[-1], "error", getattr(events[-1], "reason", ""))))[:2000] if events else ""
        fixture_digest = hashlib.sha256(json.dumps(normalized, sort_keys=True).encode()).hexdigest()
        protocol_digest = hashlib.sha256(json.dumps({
            "fixture_sha256": fixture_digest, "actual_task_message": prompt,
            "verify_before_final": verify_before_final, "host_check": "python-unittest-discover-v1",
        }, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        return {"validation_ok": passed, "model_calls": budget["usage"]["direct_model_calls"],
            "duration_ms": duration_ms,
            "verified_wall_ms": verified_wall_ms,
            "complete_measured_usage": complete_usage,
            "validation_strong_network_isolated": bool(validation and validation.sandbox_strong
                and getattr(validation, "sandbox_network_isolated", False)),
            "completion_validation_runs": validation_runs,
            "completion_checks": completion_checks,
            "completion_validation": asdict(last_validation) if completion_checks and last_validation else None,
            "verify_before_final": verify_before_final,
            "execution_budget": budget,
            "input_tokens": sum(TokenCounter.count_tokens(json.dumps(request, ensure_ascii=False)) for request in requests),
            "measured_prompt_tokens": _sum_measured("prompt_tokens"),
            "measured_cached_tokens": _sum_measured("cached_tokens"),
            "measured_completion_tokens": _sum_measured("completion_tokens"),
            "policy_violations": policy_violations,
            "tool_observations": tool_observations,
            "action_metrics": {
                "read_valid": sum(1 for e in completed if e.success and started_ops.get(e.call_id) in read_ops),
                "read_failed": sum(1 for e in completed if not e.success and started_ops.get(e.call_id) in read_ops)
                    + sum(1 for p in rejected_shell if not str(p.get("command", "")).startswith("cat >")),
                "write_valid": sum(1 for e in completed if e.success and started_ops.get(e.call_id) in write_ops),
                "write_failed": sum(1 for e in completed if not e.success and started_ops.get(e.call_id) in write_ops)
                    + sum(1 for p in rejected_shell if str(p.get("command", "")).startswith("cat >")),
                "shell_rejected": len(rejected_shell),
                "shell_rescued": sum(e.event_type == "ShellActionMapped" and e.payload.get("recovery") == "fenced_read" for e in ledger_events),
                "hallucination_rejections": hallucinations,
                "terminal_hallucination": int(bool(rejected_shell) and "invalid after one correction" in terminal_err and rejected_shell[-1].get("error_category") in {"unknown_command", "invalid_flag"}),
            },
            "fixture_sha256": fixture_digest, "trial_protocol_sha256": protocol_digest,
            "unchanged_tests": unchanged_tests, "unchanged_layout": unchanged_layout,
            "files": changed, "initial_validation": asdict(initial),
            "validation": asdict(validation) if validation else None,
            "wire_observations": [{"event": event.event_type, "payload": event.payload}
                for event in ledger_events if event.event_type in {
                    "ShellActionMapped", "ShellActionRejected", "ContextCacheObserved"}],
            "terminal_event": type(events[-1]).__name__ if events else "none",
            "terminal_error": terminal_err}
