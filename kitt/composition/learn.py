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

from kitt.composition.turn import build_turn_processor
from kitt.core.agent_runtime import install_agent_engineering
from kitt.core.autonomy_policy import AutonomyPolicy
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_events import TurnCompleted
from kitt.domain.tokens import TokenCounter
from kitt.evidence.ledger import EventLedger
from kitt.history.database import HistoryDatabase
from kitt.history.service import HistoryService
from kitt.security.workspace_fs import WorkspaceFileSystem
from kitt.security.private_state import workspace_state_dir


def run_coding_trial(client, fixture: dict[str, str], task: str, harness: str) -> dict:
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
                max_model_calls_per_turn=6, max_tool_calls_per_turn=8, max_turn_duration_seconds=600,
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
        events = list(processor.run_turn(command))
        ledger_events = processor.event_ledger.events(conversation["id"], limit=10000)
        requests = [event.payload for event in ledger_events
                    if event.event_type == "ModelRequestPrepared"]
        unchanged_tests = all(fs.read_text(path, max_bytes=16000)[0] == text for path, text in tests.items())
        actual_paths = set()
        for path in root.rglob("*.py"):
            actual_paths.add(path.relative_to(root).as_posix())
            if len(actual_paths) > 16:
                break
        unchanged_layout = actual_paths == set(normalized)
        validation = None
        if unchanged_tests and unchanged_layout and events and isinstance(events[-1], TurnCompleted):
            validation = runner.run(argv,
                timeout_seconds=30, cwd=root, sandbox_profile="workspace-write", require_strong_sandbox=True)
        passed = bool(validation and validation.returncode == 0 and validation.sandbox_strong
                      and not validation.timed_out and not validation.cancelled
                      and test_count(validation) == test_count(initial))
        changed = {path: fs.read_text(path, max_bytes=16000)[0] for path in normalized if path not in tests}
        budget = processor.execution_budget_snapshots[command.turn_id]
        return {"validation_ok": passed, "model_calls": budget["usage"]["direct_model_calls"],
            "execution_budget": budget,
            "input_tokens": sum(TokenCounter.count_tokens(json.dumps(request, ensure_ascii=False)) for request in requests),
            "fixture_sha256": hashlib.sha256(json.dumps(normalized, sort_keys=True).encode()).hexdigest(),
            "unchanged_tests": unchanged_tests, "unchanged_layout": unchanged_layout,
            "files": changed, "initial_validation": asdict(initial),
            "validation": asdict(validation) if validation else None,
            "wire_observations": [{"event": event.event_type, "payload": event.payload}
                for event in ledger_events if event.event_type in {
                    "ShellActionMapped", "ShellActionRejected", "ContextCacheObserved"}],
            "terminal_event": type(events[-1]).__name__ if events else "none",
            "terminal_error": str(getattr(events[-1], "error", getattr(events[-1], "reason", "")))[:2000] if events else ""}
