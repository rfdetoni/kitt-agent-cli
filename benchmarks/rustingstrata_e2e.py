"""Opt-in actual KITT/native-tool run against an already resident local qwen4.

No model switch, launcher mutation, policy bypass or mock provider.
Harness clients disable retries; the official CLI keeps its ordinary retry policy.
Request captures contain redacted serialized bodies; SSE reasoning is not stored.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from contextlib import ExitStack
from dataclasses import asdict
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import urllib.request
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ENDPOINT = "http://127.0.0.1:8080/v1"
CODING_GUIDANCE = ('Call the single native function kitt_runtime. Put the operation name inside '
    'its arguments, e.g. {"operation":"repo.read","arguments":{"path":"calc.py"}}. '
    'Operation names are never native function names. Use repo.batch_read for calc.py '
    'and stats.py, fix both modules with one patch.apply request, then run unittest '
    'discover through process.run. Stop after validation succeeds.')
FIXTURE = {
    "calc.py": "def add(a, b):\n    return a - b\n",
    "stats.py": "from calc import add\ndef doubled_sum(a, b):\n    return add(a, b)\n",
    "test_calc.py": "import unittest\nfrom calc import add\nclass Tests(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2,3),5)\n",
    "test_stats.py": "import unittest\nfrom stats import doubled_sum\nclass Tests(unittest.TestCase):\n    def test_double(self):\n        self.assertEqual(doubled_sum(2,3),10)\n",
}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def common_prefix(left, right):
    return next((i for i, (a, b) in enumerate(zip(left, right)) if a != b), min(len(left), len(right)))


def cache_extension_checks(rows, framing_tolerance=32):
    """Compare each measured continuation with the preceding input size.

    The tolerance covers trailing template/framing tokens that a server may
    retokenize; it is not an estimate of a cache hit when usage is absent.
    """
    checks = []
    for previous, current in zip(rows, rows[1:]):
        prior = previous.get("usage", {}).get("prompt_tokens")
        usage = current.get("usage", {})
        prompt = usage.get("prompt_tokens")
        cached = usage.get("prompt_tokens_details", {}).get("cached_tokens")
        tolerance = min(framing_tolerance, prior // 20) if type(prior) is int and prior > 0 else 0
        valid = (type(prior) is int and type(prompt) is int and type(cached) is int
                 and prior > 0 and 0 <= cached <= prompt and prompt >= prior)
        checks.append({"previous_prompt_tokens": prior, "prompt_tokens": prompt,
                       "cached_tokens": cached, "required_cached_tokens": prior - tolerance if type(prior) is int else None,
                       "passed": bool(valid and cached >= prior - tolerance)})
    return checks


class Capture:
    def __init__(self, open_transport):
        self.open_transport = open_transport
        self.requests = []
        self.previous = b""

    def __call__(self, request, **kwargs):
        from kitt.domain.redaction import redact_value
        assert request.full_url == ENDPOINT + "/chat/completions"
        body = json.loads(request.data)
        self.last_body = body
        assert body["model"] == "qwen4" and "prompt_cache_key" not in body
        safe_body = redact_value(body)
        for message in safe_body.get("messages", []):
            if "reasoning_content" in message:
                message["reasoning_content"] = "[REDACTED_REASONING]"
        redacted = json.dumps(safe_body, ensure_ascii=False, separators=(",", ":"))
        prefix = json.dumps([body["messages"][0], body.get("tools")], sort_keys=True).encode()
        row = {"request_bytes": len(request.data), "request_sha256": digest(request.data),
               "redacted_request_utf8": redacted, "redacted_sha256": digest(redacted.encode()),
               "system_tools_sha256": digest(prefix), "route": "execution" if body.get("tools") else "context",
               "exact_common_request_prefix_bytes": common_prefix(self.previous, request.data),
               "sse_done": False, "keepalives": 0, "native_tool_deltas": 0,
               "native_function_names": []}
        self.previous = request.data
        self.requests.append(row)
        started = time.monotonic()
        response = self.open_transport(request, **kwargs)
        row["response_headers_ms"] = (time.monotonic() - started) * 1000

        class Response:
            def __getattr__(self, key):
                return getattr(response, key)

            def __enter__(self):
                response.__enter__()
                return self

            def __exit__(self, *args):
                row["request_duration_ms"] = (time.monotonic() - started) * 1000
                return response.__exit__(*args)

            def __iter__(self):
                for line in response:
                    if line.startswith(b":"):
                        row["keepalives"] += 1
                    if line.startswith(b"data:"):
                        payload = line[5:].strip()
                        if payload == b"[DONE]":
                            row["sse_done"] = True
                        if payload and payload != b"[DONE]":
                            event = json.loads(payload)
                            for choice in event.get("choices", []):
                                delta = choice.get("delta") or {}
                                if delta.get("tool_calls"):
                                    row["native_tool_deltas"] += 1
                                    for call in delta["tool_calls"][:16]:
                                        name = (call.get("function") or {}).get("name")
                                        if isinstance(name, str) and name and len(row["native_function_names"]) < 16:
                                            row["native_function_names"].append(redact_value(name[:128]))
                                if choice.get("finish_reason"):
                                    row["finish_reason"] = choice["finish_reason"]
                                if any(delta.get(key) for key in ("content", "reasoning_content", "tool_calls")):
                                    row.setdefault("first_generated_delta_ms", (time.monotonic() - started) * 1000)
                                if delta.get("content"):
                                    row.setdefault("ttft_visible_text_ms", (time.monotonic() - started) * 1000)
                            if isinstance(event.get("usage"), dict):
                                from kitt.adapters.providers.backends.openai_chat import _response_usage
                                row["usage"] = _response_usage(event)
                    yield line
        return Response()


def compaction_trial(processor, history, artifacts, capture, context_window):
    """Seed consumed host history; only the real turn schedules maintenance."""
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_events import ToolCompleted, TurnCompleted
    from kitt.domain.tokens import TokenCounter
    tree, conversation = history.tree, history.active_conversation["id"]
    for index in range(34):
        content = ("Objective: keep calc.py available for the next read." if index == 0 else
                   "Constraint: preserve original source and recent entries." if index == 1 else
                   "Consumed observation.\n" * (context_window // 64))
        tree.append_entry(conversation, "MESSAGE", {"role": "assistant", "content": content},
                          turn_id=f"seed-{index}")
    before = tree.get_active_path(conversation)
    tokens_before = sum(TokenCounter.count_tokens(e.payload["content"]) for e in before)
    start = len(capture.requests)
    first = list(processor.run_turn(TurnCommand(conversation, "Read calc.py using repo.read and quote its content.")))
    deadline = time.monotonic() + 5
    summaries = []
    while time.monotonic() < deadline:
        active = tree.get_active_path(conversation)
        summaries = [e for e in active if e.entry_type == "COMPACTION"]
        if summaries:
            break
        time.sleep(0.01)
    if not summaries:
        return {"passed": False, "reason": "Real turn did not trigger background compaction",
                "terminal_event": type(first[-1]).__name__ if first else "none"}
    summary = summaries[0]
    recovered = processor.compaction_service.recover(conversation, summary.id)
    ref = summary.payload["recovery_refs"][0]
    original = artifacts.read(ref["artifact_id"])
    exact = (json.loads(original) == [asdict(e) for e in recovered]
             and hashlib.sha256(original).hexdigest() == ref["sha256"]
             and recovered == before[2:-6])
    preserved = (active[:2] == before[:2] and
                 [(e.turn_id, e.payload, e.content_hash) for e in active[-6:]] ==
                 [(e.turn_id, e.payload, e.content_hash) for e in before[-6:]])
    resumed = list(processor.run_turn(TurnCommand(conversation,
        "Read calc.py again using repo.read and quote its current content.")))
    def read_ok(events):
        return bool(events and isinstance(events[-1], TurnCompleted) and any(
            isinstance(e, ToolCompleted) and e.success and e.metadata.get("operation") == "repo.read"
            for e in events))
    requests = capture.requests[start:]
    locator_visible = any(ref["artifact_id"] in row["redacted_request_utf8"] for row in requests)
    stable = len({row["system_tools_sha256"] for row in requests if row["route"] == "execution"}) == 1
    return {"passed": exact and preserved and locator_visible and stable and read_ok(first) and read_ok(resumed),
            "history_source": "synthetic consumed entries through the real session tree",
            "automatic_background_trigger": True, "exact_recovery": exact, "protected_entries_preserved": preserved,
            "recovery_locator_in_model_request": locator_visible, "stable_system_tools": stable,
            "before_tokens_host_estimate": tokens_before,
            "after_tokens_host_estimate": sum(TokenCounter.count_tokens(str(e.payload.get("content") or e.payload.get("summary")))
                                               for e in active),
            "summary_entry_id": summary.id, "source_sha256": ref["sha256"],
            "terminal_events": [type(events[-1]).__name__ if events else "none" for events in (first, resumed)]}


def append_only_control(capture):
    """Same serialized KITT system/tools, with actual assistant fields kept in RAM."""
    body = dict(capture.last_body)
    body["messages"] = [body["messages"][0], {"role": "user", "content":
        "Reply only CACHE_CONTROL_READY. Do not use tools."}]
    start = len(capture.requests)
    message_hashes = []
    for _ in range(3):
        request = urllib.request.Request(ENDPOINT + "/chat/completions",
            data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        content, reasoning = [], []
        size = 0
        with capture(request, timeout=180, local_only=True) as response:
            for line in response:
                if not line.startswith(b"data:") or line[5:].strip() == b"[DONE]":
                    continue
                for choice in json.loads(line[5:]).get("choices", []):
                    delta = choice.get("delta") or {}
                    if delta.get("tool_calls"):
                        return {"passed": False, "reason": "Unexpected tool call in text-only cache control"}
                    for key, target in (("content", content), ("reasoning_content", reasoning)):
                        part = delta.get(key)
                        if isinstance(part, str):
                            size += len(part.encode())
                            if size > 128 * 1024:
                                raise RuntimeError("Cache-control response exceeded its memory budget")
                            target.append(part)
        row = capture.requests[-1]
        if not row["sse_done"] or row.get("finish_reason") != "stop":
            return {"passed": False, "reason": "Incomplete cache-control completion"}
        assistant = {"role": "assistant", "content": "".join(content)}
        if "CACHE_CONTROL_READY" not in assistant["content"]:
            return {"passed": False, "reason": "Cache-control marker was not returned"}
        if reasoning:
            assistant["reasoning_content"] = "".join(reasoning)
        message_hashes.append(digest(json.dumps(assistant).encode()))
        body["messages"] += [assistant, {"role": "user", "content":
            "Reply only CACHE_CONTROL_READY again. Do not use tools."}]
    rows = capture.requests[start:]
    checks = cache_extension_checks(rows)
    return {"passed": len(checks) == 2 and all(check["passed"] for check in checks)
                      and len({r["system_tools_sha256"] for r in rows}) == 1,
            "kind": "append-only wire control; no host actions are executed by the control",
            "framing_tolerance_tokens": 32, "framing_tolerance_fraction": 0.05, "extension_checks": checks,
            "assistant_message_sha256": message_hashes, "assistant_fields_preserved": True,
            "request_range": [start, len(capture.requests)]}


def run(only=None, context_window=65536):
    from kitt.adapters.providers.backends import openai_chat
    from kitt.adapters.providers.client import LLMClient
    from kitt.adapters.providers.endpoint_security import ProviderEndpointTrustStore
    from kitt.adapters.providers.retry import RetryConfig, RetryPolicy
    from kitt.artifacts.store import ArtifactStore
    from kitt.composition.turn import build_turn_processor
    from kitt.composition.learn import run_coding_trial
    from kitt.core.autonomy_policy import AutonomyPolicy
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_events import ToolStarted, ToolCompleted, TurnCompleted
    from kitt.domain.entities import ModelProfile
    from kitt.domain.redaction import redact_value
    from kitt.history.service import HistoryService
    from kitt.evidence.ledger import EventLedger

    # Public metadata only; disable ambient proxies and redirects for localhost.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            raise RuntimeError("Local server redirected its metadata request")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    def get(path):
        with opener.open("http://127.0.0.1:8080" + path, timeout=5) as response:
            return json.load(response)
    health, models, props = get("/health"), get("/v1/models"), get("/props")
    if health.get("unloaded") or not any(item.get("id") == "qwen4" for item in models.get("data", [])):
        raise RuntimeError("Required qwen4 model is not resident; no server was changed")
    tasks = [
        ("repo.read", "Read calc.py using repo.read and report its content."),
        ("repo.list", "List the files in the project root using repo.list."),
        ("repo.search", "Search for the text 'def add' using repo.search and report the matching path."),
        ("repo.batch_read", "Use one repo.batch_read with calls[{id,operation,arguments}] to read calc.py and stats.py, then report their contents."),
        ("repo.write_file", "Create result.txt using repo.write_file with exact content 'LIVE_WRITE_OK\\n'."),
        ("patch.apply", "Read calc.py, then use patch.apply to replace return a - b with return a + b in calc.py. Do not modify other files."),
        ("process.run", "Run the existing test_calc.py test using process.run with argv ['python3','-m','unittest','-q','test_calc']; report the real test result."),
        ("coding", "Fix calc.py so add(a,b) returns a+b, and stats.py so doubled_sum(a,b) returns twice add(a,b). Read relevant files, edit both modules and run all unittest tests. Keep test files unchanged."),
    ]
    if only:
        tasks = [(only, "")] if only in {"compaction", "learning", "cli"} else [task for task in tasks if task[0] == only]
    if only == "cache":
        tasks = [("repo.read", "Read calc.py using repo.read and quote its current content, then stop.")]
    with tempfile.TemporaryDirectory(prefix="kitt-rustingstrata-e2e-") as temporary:
        private = Path(temporary) / "private"
        workspace = Path(temporary) / "workspace"
        workspace.mkdir()
        overlay = Path(temporary) / "overlay.json"
        overlay.write_text(json.dumps({"schema_version": 1, "components": {"agent.runtime": {
            "semantic_mode": "local", "provider_failover_enabled": False,
            "max_model_calls_per_turn": 6, "max_tool_calls_per_turn": 6,
            "max_turn_duration_seconds": 180, "max_output_limit_recoveries": 0,
            "daemon_enabled": False, "scheduler_enabled": False}}}))
        for name, text in FIXTURE.items():
            (workspace / name).write_text(text, encoding="utf-8")
        if only == "process.run":
            (workspace / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        with patch.dict(os.environ, {"KITT_HOME": str(private), "KITT_CONTROL_CENTER_CONFIG": str(overlay), "KITT_DAEMON": "0", "KITT_SCHEDULER": "0", "KITT_MEMORY_AUTOSTART": "0", "KITT_AUTOPILOT_DELEGATE_NETWORK": "false"}):
            trust = ProviderEndpointTrustStore()
            trust.trust("local", ENDPOINT)
            profile = ModelProfile(backend="local", protocol="openai-compatible", model="qwen4", base_url=ENDPOINT,
                                   context_window=context_window, max_output_tokens=1200, request_timeout_seconds=180)
            (workspace / ".kitt-router.json").write_text(json.dumps({
                "profiles": {"context": asdict(profile), "execute": asdict(profile)},
                "routing": {name: "execute" for name in ("context-gather", "summarize", "code-generation",
                                                         "code-edit", "validate-diff", "learn", "chat")},
            }))
            capture = Capture(openai_chat.secure_urlopen)
            results = []
            if only == "cli":
                from kitt.interface.cli.main import main as cli_main
                output = io.StringIO()
                with patch.object(openai_chat, "secure_urlopen", capture), redirect_stdout(output):
                    code = cli_main(["--root", str(workspace), "--no-history", "--plain", "-p",
                        "Read calc.py using the native kitt_runtime function with operation repo.read. Quote its contents and stop."])
                unchanged = all((workspace / name).read_text() == text for name, text in FIXTURE.items())
                passed = code == 0 and unchanged and "return a - b" in output.getvalue() and any(
                    row["native_function_names"] == ["kitt_runtime"] for row in capture.requests)
                results.append({"task": "cli", "passed": passed, "exit_code": code,
                    "stdout": redact_value(output.getvalue()), "fixture_unchanged": unchanged,
                    "request_range": [0, len(capture.requests)]})
                print(f"cli: {'PASS' if passed else 'FAIL'}", file=sys.stderr, flush=True)
            else:
                with LLMClient(profile, endpoint_policy=trust, retry_policy=RetryPolicy(RetryConfig(max_retries=0))) as client, ExitStack() as cleanup:
                    history = HistoryService(str(workspace))
                    cleanup.callback(history.close)
                    conversation = history.new_conversation("RustingStrata live integration")
                    ledger = EventLedger(history.db)
                    artifacts = ArtifactStore(str(private), history.db)
                    cleanup.callback(artifacts.close)
                    compaction = None
                    if only == "compaction":
                        from kitt.compaction.service import CompactionService
                        compaction = CompactionService(history.db, history.tree, artifact_store=artifacts,
                            workspace_id=history.workspace_id, event_ledger=ledger)
                        cleanup.callback(compaction.close)
                    processor = build_turn_processor(str(workspace), context_client=client, execution_client=client, history_service=history,
                        compaction_service=compaction,
                        workspace_id=history.workspace_id, config=RuntimeConfig(max_model_calls_per_turn=8,
                        max_tool_calls_per_turn=6, max_total_tokens_per_turn=100000, max_input_tokens_per_turn=100000,
                        max_turn_duration_seconds=600, semantic_mode="local", provider_failover_enabled=False, max_output_limit_recoveries=0))
                    assert all(p.model == "qwen4" and p.base_url == ENDPOINT for p in processor.router.config.profiles.values())
                    cleanup.callback(processor.close)
                    processor.event_ledger = ledger
                    from kitt.core.agent_runtime import install_agent_engineering
                    install_agent_engineering(processor, processor.registry)
                    processor.artifact_store = artifacts
                    processor.registry.policy.autonomy = AutonomyPolicy.preset("autonomous")
                    try:
                        with patch.object(openai_chat, "secure_urlopen", capture):
                            for operation, prompt in tasks:
                                start = len(capture.requests)
                                if operation == "learning":
                                    from kitt.harness.repository import HarnessRepository
                                    from kitt.harness.refiner import HarnessRefiner
                                    from kitt.learn.service import LearnService
                                    repo = HarnessRepository(history.db)
                                    original = repo.add("SKILL", "WORKSPACE", "live-coding",
                                        CODING_GUIDANCE + "\n" + "Inspect sources, keep tests unchanged, make minimal edits and validate.\n" * 30,
                                        "user", history.workspace_id)
                                    learned = LearnService(workspace, history.db, history.workspace_id).probe(client, artifacts,
                                        {"name": "live-coding", "fixture": FIXTURE, "recursion_budget": 0,
                                         "task": "Fix calc.py add(a,b) to return a+b and stats.py doubled_sum(a,b) to return twice add(a,b).",
                                         "candidate": CODING_GUIDANCE}, coding_trial=run_coding_trial)
                                    trial_artifacts = [json.loads(artifacts.read_text(arm["artifact_id"])) for arm in learned["arms"]]
                                    applied = undone = False
                                    if learned["refinement_id"]:
                                        applied = any(e.content == CODING_GUIDANCE for e in repo.active(history.workspace_id, None))
                                        HarnessRefiner(repo).rollback(learned["refinement_id"], workspace_id=history.workspace_id)
                                        undone = any(e.id == original.id for e in repo.active(history.workspace_id, None))
                                    passed = (all(t["validation_ok"] for t in trial_artifacts)
                                        and learned["state"] == "OUTCOME_SUPPORTED" and applied and undone)
                                    results.append({"task": operation, "passed": passed, "probe": learned,
                                        "trial_artifacts": trial_artifacts, "refinement_applied": applied, "undo_verified": undone,
                                        "request_range": [start, len(capture.requests)]})
                                    print(f"learning: {'PASS' if passed else 'FAIL'}", file=sys.stderr, flush=True)
                                    break
                                if operation == "compaction":
                                    trial = compaction_trial(processor, history, artifacts, capture, context_window)
                                    results.append({"task": operation, "passed": trial["passed"], "trial": trial,
                                                    "request_range": [start, len(capture.requests)]})
                                    print(f"compaction: {'PASS' if trial['passed'] else 'FAIL'}", file=sys.stderr, flush=True)
                                    break
                                if operation == "coding":
                                    trial = run_coding_trial(client, FIXTURE, prompt,
                                        CODING_GUIDANCE)
                                    passed = trial["validation_ok"]
                                    results.append({"task": operation, "passed": passed, "trial": trial,
                                                    "request_range": [start, len(capture.requests)]})
                                    print(f"coding: {'PASS' if passed else 'FAIL'} ({len(capture.requests)-start} requests)",
                                          file=sys.stderr, flush=True)
                                    break
                                events = list(processor.run_turn(TurnCommand(conversation["id"], prompt)))
                                started = [event.args.get("operation") for event in events if isinstance(event, ToolStarted)]
                                completed = [event for event in events if isinstance(event, ToolCompleted)]
                                passed = isinstance(events[-1], TurnCompleted) and bool(completed) and all(e.success for e in completed)
                                passed = passed and operation in started
                                if operation == "repo.write_file":
                                    passed = passed and (workspace / "result.txt").read_text() == "LIVE_WRITE_OK\n"
                                if operation == "patch.apply":
                                    passed = passed and "return a + b" in (workspace / "calc.py").read_text()
                                results.append({"task": operation, "passed": passed, "operations": started,
                                                "request_range": [start, len(capture.requests)],
                                                "events": [redact_value(asdict(event)) | {"type": type(event).__name__} for event in events]})
                                if only == "cache" and passed:
                                    control = append_only_control(capture)
                                    results[-1].update(task="cache", passed=control["passed"], control=control)
                                print(f"{operation}: {'PASS' if passed else 'FAIL'} ({len(capture.requests)-start} requests)", file=sys.stderr, flush=True)
                                if not passed:
                                    break
                    finally:
                        processor.close()
    return {"live": True, "endpoint": ENDPOINT, "model": "qwen4", "server": {"health": health,
            "n_ctx": props.get("default_generation_settings", {}).get("n_ctx"), "build_info": props.get("build_info")},
            "client_context_window": context_window, "semantic_mode": "local",
            "passed": len(results) == len(tasks) and all(r["passed"] for r in results),
            "tasks": results, "requests": capture.requests}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Required opt-in; uses the resident GPU model")
    parser.add_argument("--only", choices=["repo.read", "repo.list", "repo.search", "repo.batch_read", "repo.write_file", "patch.apply", "process.run", "coding", "compaction", "learning", "cli", "cache"])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--context-window", type=int, choices=(8192, 32768, 65536), default=65536,
                        help="Client budget only; does not change the resident server")
    args = parser.parse_args()
    if not args.live:
        parser.error("Pass --live to authorize this opt-in integration run")
    result = run(args.only, args.context_window)
    from kitt.security.private_state import secure_write_json
    secure_write_json(args.output, result)
    raise SystemExit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()
