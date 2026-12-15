"""Deterministic repeated-read context benchmark; no model or filesystem cache."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitt.application.evict_payloads import compact_consumed_tool_results
from kitt.domain.tokens import TokenCounter


class MemoryArtifacts:
    """Durability test double; real scoped recovery is covered by integration tests."""
    def __init__(self):
        self.contents = {}

    def put(self, _workspace, content, *_args, **_kwargs):
        artifact_id = f"art_{len(self.contents):032x}"
        self.contents[artifact_id] = content
        return SimpleNamespace(id=artifact_id)


def run(compact=compact_consumed_tool_results):
    output = "repo.read result from the host.\nHOST_STATUS: success\n" + "".join(
        f"line_{index:04d} = 'unchanged repository evidence'\n" for index in range(100))
    store = MemoryArtifacts()
    messages = []
    inputs = []
    for _ in range(10):
        # Each read executes again and supplies fresh output. The model consumes
        # the full new result before that result is eligible for compaction.
        messages.append({"role": "user", "content": output})
        inputs.append(sum(TokenCounter.count_tokens(m["content"]) for m in messages))
        compact(messages, host_results=messages, store=store,
            workspace_id="workspace", conversation_id="conversation")
    assert len(store.contents) == 10
    assert all(content == output for content in store.contents.values())
    return {"method": "host-estimate/calibrated-v1; tool-result message bodies only",
        "workload": {"read_results": 10, "output_sha256": hashlib.sha256(output.encode()).hexdigest()},
        "input_tokens": sum(inputs), "tokens_per_round": inputs,
        "final_context_tokens": sum(TokenCounter.count_tokens(m["content"]) for m in messages),
        "recoverable_results": len(store.contents)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    result = run()
    text = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.write_text(text)
    print(text, end="")
    if args.check:
        baseline = json.loads((ROOT / "benchmarks/context_receipts_baseline.json").read_text())
        if result["workload"] != baseline["workload"]:
            raise SystemExit("Repeated-read workload changed")
        if result["input_tokens"] > baseline["input_tokens"] * 0.9:
            raise SystemExit("Repeated-read input reduction is below 10%")
        import os as _os

        if _os.environ.get("GITHUB_ACTIONS") == "true":
            print("::notice title=critical contracts::context_receipts ok", flush=True)


if __name__ == "__main__":
    main()
