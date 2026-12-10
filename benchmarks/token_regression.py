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
        "import sys,json; from kitt.cli.main import main; "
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


def run_benchmark():
    from kitt.artifacts.store import ArtifactStore
    from kitt.context_filter.prompt_budget import TokenCounter
    from kitt.core.autonomy_policy import AutonomyPolicy
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_events import TurnCompleted, ToolCompleted
    from kitt.core.turn_processor import TurnProcessor
    from kitt.domain.entities import ModelProfile
    from kitt.evidence.ledger import EventLedger
    from kitt.history.service import HistoryService

    requests = []
    content = "".join(f"line_{i:04d} = 'deterministic benchmark data'\n" for i in range(200))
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
        processor = TurnProcessor(root_dir=root, execution_client=LocalProvider(),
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
            assert isinstance(events[-1], TurnCompleted), events[-1]
            assert len(requests) == 10, len(requests)
            completed = [e for e in events if isinstance(e, ToolCompleted)]
            assert len(completed) == 9 and all(e.success for e in completed), completed
            assert all((Path(root) / f"file_{i}.py").read_text() == content for i in range(5))
        finally:
            processor.close()
            processor.registry.close()
            history.db.close()

    per_round = [TokenCounter.count_tokens(r["system_prompt"]) +
                 TokenCounter.count_messages(r["messages"]).count +
                 TokenCounter.count_tokens(canonical(r["tools"])) for r in requests]
    return {"workload": {"model_calls": len(requests), "tool_calls": 9, "files": 5,
                         "written_bytes": len(content.encode()) * 5},
            "token_method": "host-estimate/calibrated-v1; includes native schemas",
            "input_tokens": sum(per_round), "tokens_per_round": per_round,
            "prefix_sha256": [hashlib.sha256(canonical([r["system_prompt"], r["tools"]]).encode()).hexdigest() for r in requests],
            "request_bytes_per_round": [len(canonical(r).encode()) for r in requests],
            "events_read": sum(event_reads), "event_read_batches": event_reads,
            "startup": startup()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = run_benchmark()
    encoded = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")


if __name__ == "__main__":
    main()
