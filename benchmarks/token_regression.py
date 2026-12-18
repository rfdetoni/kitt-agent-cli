"""Deterministic local-provider turn; no network or external model required.

Run with the project's Python environment. Tokens are host estimates, not a
claim about any model tokenizer or actual KV-cache reuse.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def startup(samples=3):
    durations = []
    counts = []
    probe = (
        "import sys,json; from kitt.interface.cli.main import main; "
        "\ntry: main(['--help'])"
        "\nexcept SystemExit as e:"
        "\n assert e.code in (None,0)"
        "\nprint('MODULES:'+json.dumps([m for m in sys.modules if m == 'kitt' or m.startswith('kitt.')]))"
    )
    for _ in range(samples):
        start = time.perf_counter()
        result = subprocess.run([sys.executable, "-c", probe], cwd=ROOT,
                                capture_output=True, text=True, timeout=60, check=True)
        durations.append((time.perf_counter() - start) * 1000)
        counts.append(len(json.loads(result.stdout.rsplit("MODULES:", 1)[1])))
    return {"median_ms": round(statistics.median(durations), 2),
            "samples_ms": [round(n, 2) for n in durations], "kitt_modules": counts}


def _check(condition, detail=""):
    if not condition:
        raise AssertionError(detail)


def run_benchmark():
    from kitt.composition.turn import build_turn_processor
    from kitt.artifacts.store import ArtifactStore
    from kitt.domain.tokens import TokenCounter
    from kitt.core.autonomy_policy import AutonomyPolicy
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_events import TurnCompleted, ToolCompleted
    from kitt.domain.entities import ModelProfile
    from kitt.evidence.ledger import EventLedger
    from kitt.history.service import HistoryService

    requests = []
    # Double quotes: stable under ruff/black formatting when a formatter
    # is on PATH (CI installs ruff), so the workload is deterministic.
    content = "".join(f'line_{i:04d} = "deterministic benchmark data"\n' for i in range(200))
    operations = [("repo.write_file", {"path": f"file_{i}.py", "content": content}) for i in range(5)]
    operations += [("repo.read", {"path": f"file_{i}.py", "start_line": 1, "end_line": 200}) for i in range(4)]

    class LocalProvider:
        profile = ModelProfile(backend="ollama", protocol="openai-compatible",
                               model="deterministic-local", context_window=32768,
                               max_output_tokens=4096)

        def chat_stream(self, messages, system_prompt="", **kwargs):
            requests.append(json.loads(canonical({"system_prompt": system_prompt,
                "messages": messages, "tools": kwargs.get("tool_definitions", []),
                "segment_order": [s["kind"] for s in (kwargs.get("context_envelope") or {}).get("segments", [])]})))
            index = len(requests) - 1
            if index < len(operations):
                op, args = operations[index]
                yield '<kitt-tool>' + canonical({"name": "kitt_runtime", "arguments":
                    {"operation": op, "arguments": args}}) + '</kitt-tool>'
            else:
                yield "Created five files and verified four reads."

    with tempfile.TemporaryDirectory(prefix="kitt-token-benchmark-") as root:
        history = HistoryService(root)
        conversation = history.new_conversation("Token regression")
        processor = build_turn_processor(root_dir=root, execution_client=LocalProvider(),
            history_service=history, workspace_id=history.workspace_id,
            config=RuntimeConfig(max_model_calls_per_turn=12, max_tool_calls_per_turn=12,
                                 max_total_tokens_per_turn=1000000, max_input_tokens_per_turn=1000000))
        processor.event_ledger = EventLedger(history.db)
        processor.artifact_store = ArtifactStore(root, history.db)
        processor.registry.policy.autonomy = AutonomyPolicy.preset("autonomous")
        event_reads = []
        original_events = processor.event_ledger.events
        original_latest_event = processor.event_ledger.latest_event

        def counted_events(*args, **kwargs):
            rows = original_events(*args, **kwargs)
            event_reads.append(len(rows))
            return rows

        processor.event_ledger.events = counted_events

        def counted_latest_event(*args, **kwargs):
            row = original_latest_event(*args, **kwargs)
            event_reads.append(int(row is not None))
            return row

        processor.event_ledger.latest_event = counted_latest_event
        try:
            events = list(processor.run_turn(TurnCommand(conversation["id"],
                "Create file_0.py, file_1.py, file_2.py, file_3.py and file_4.py, "
                "then read file_0.py through file_3.py to verify the contents.")))
            _check(isinstance(events[-1], TurnCompleted), f"{type(events[-1]).__name__}:{events[-1]!r:.200}")
            _check(len(requests) == 10, len(requests))
            completed = [e for e in events if isinstance(e, ToolCompleted)]
            _check(len(completed) == 9 and all(e.success for e in completed), completed)
            for i in range(5):
                actual = (Path(root) / f"file_{i}.py").read_text()
                _check(actual == content, f"file={i} len={len(actual)}/{len(content)} "
                       f"head={actual[:40]!r} tail={actual[-40:]!r}")
            first_turn_requests = list(requests)
            first_turn_event_reads = list(event_reads)
            followup = list(processor.run_turn(TurnCommand(conversation["id"],
                "Inspect file_0.py and report whether the previous verification succeeded.")))
            _check(isinstance(followup[-1], TurnCompleted), f"{type(followup[-1]).__name__}:{followup[-1]!r:.200}")
            followup_requests = requests[len(first_turn_requests):]
            _check(bool(followup_requests), "Follow-up turn did not reach the provider")
        finally:
            processor.close()
            processor.registry.close()
            history.db.close()

    requests = first_turn_requests

    def prefix_hash(request):
        return hashlib.sha256(canonical([request["system_prompt"], request["tools"]]).encode()).hexdigest()

    from kitt.domain.context_projection import first_divergent_message_index

    per_round = [TokenCounter.count_tokens(r["system_prompt"]) +
                 TokenCounter.count_messages(r["messages"]).count +
                 TokenCounter.count_tokens(canonical(r["tools"])) for r in requests]
    reusable_prefix = [0]
    new_input_per_round = [per_round[0]] if per_round else []
    divergences = []
    for prev_req, cur_req, cur_tokens in zip(requests, requests[1:], per_round[1:]):
        if prefix_hash(prev_req) != prefix_hash(cur_req):
            div_idx = 0
            reused = 0
        else:
            div_idx = first_divergent_message_index(prev_req["messages"], cur_req["messages"])
            kept = cur_req["messages"][:div_idx] if div_idx is not None else prev_req["messages"]
            reused = (
                TokenCounter.count_tokens(cur_req["system_prompt"])
                + TokenCounter.count_messages(kept).count
                + TokenCounter.count_tokens(canonical(cur_req["tools"]))
            )
        divergences.append(div_idx)
        reusable_prefix.append(reused)
        new_input_per_round.append(max(0, cur_tokens - reused))

    return {"workload": {"model_calls": len(requests), "tool_calls": 9, "files": 5,
                         "written_bytes": len(content.encode()) * 5},
            "token_method": "host-estimate/calibrated-v1; includes native schemas",
            "input_tokens": sum(per_round), "tokens_per_round": per_round,
            "reusable_prefix_tokens_per_round": reusable_prefix,
            "new_input_tokens": sum(new_input_per_round),
            "new_input_tokens_per_round": new_input_per_round,
            "prefix_divergences": divergences,
            "prefix_sha256": [prefix_hash(r) for r in requests],
            "followup_prefix_sha256": [prefix_hash(r) for r in followup_requests],
            "system_tokens_per_round": [TokenCounter.count_tokens(r["system_prompt"]) for r in requests],
            "request_bytes_per_round": [len(canonical(r).encode()) for r in requests],
            "events_read": sum(first_turn_event_reads), "event_read_batches": first_turn_event_reads,
            "followup_events_read": sum(event_reads[len(first_turn_event_reads):]),
            "startup": startup()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check", action="store_true", help="Enforce lean regression budgets against the committed baseline")
    args = parser.parse_args()
    try:
        result = run_benchmark()
    except Exception as exc:
        print(f"::error title=token regression::{type(exc).__name__}: {exc}", flush=True)
        raise
    encoded = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")
    if args.check:
        baseline = json.loads((ROOT / "benchmarks/token_baseline.json").read_text(encoding="utf-8"))
        failures = []
        if result["workload"] != baseline["workload"]:
            failures.append("benchmark workload changed")
        if result["new_input_tokens"] > baseline["input_tokens"] * 0.30:
            failures.append("new input tokens exceed 30% of baseline")
        if result["input_tokens"] > baseline["input_tokens"]:
            failures.append("cumulative input tokens exceed baseline")
        if any(div is not None for div in result["prefix_divergences"]):
            failures.append("message prefix diverged within turn")
        if len(set(result["prefix_sha256"] + result["followup_prefix_sha256"])) != 1:
            failures.append("system + native tools prefix changed within/between turns")
        if max(result["system_tokens_per_round"]) > 800:
            failures.append("fixed system contract exceeds 800 estimated tokens")
        if result["startup"]["median_ms"] >= 300:
            failures.append("help startup median exceeds 300 ms")
        if max(result["startup"]["kitt_modules"]) >= 60:
            failures.append("help imports 60 or more KITT modules")
        if failures:
            for failure in failures:
                print(f"::error title=token regression::{failure}", flush=True)
            parser.exit(1, "Lean regression gate failed: " + "; ".join(failures) + "\n")


if __name__ == "__main__":
    main()
