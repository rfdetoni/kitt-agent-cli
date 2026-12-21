"""Compare legacy per-chunk formatting with one aggregate trace in isolation."""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import platform
import statistics
import sys
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kitt.adapters.observability.logging import StructuredFormatter, TRACE_LEVEL, summarize_trace_text
from kitt.adapters.providers.client import _StreamingTraceSummary


def measure(chunks: int = 1026, repeats: int = 20) -> dict:
    samples = {"legacy": [], "aggregate": []}
    formatter = StructuredFormatter()
    fragments = tuple("fixture-" + str(i) for i in range(chunks))

    def emit(name, **fields):
        record = logging.LogRecord("kitt.bench", TRACE_LEVEL, "", 0, name, (), None)
        record.extra_data = {"event": name, **fields}
        formatter.format(record)

    for _ in range(repeats):
        for arm in ("legacy", "aggregate"):
            started = time.perf_counter_ns()
            summary = _StreamingTraceSummary()
            for fragment in fragments:
                summary.update(fragment)
                if arm == "legacy":
                    emit("llm.response.chunk", chunk=summarize_trace_text(fragment))
            emit("llm.response.complete", **summary.summary())
            samples[arm].append((time.perf_counter_ns() - started) / 1_000_000)
    return {
        "scope": "in-memory response log formatting and hashing; not model or disk latency",
        "machine": {"os": platform.system(), "architecture": platform.machine()},
        "chunks": chunks, "repeats": repeats,
        "arms": {key: {
            "lines_per_response": 1 if key == "aggregate" else chunks + 1,
            "p50_ms": statistics.median(rows),
            "p95_ms": statistics.quantiles(rows, n=100, method="inclusive")[94],
        } for key, rows in samples.items()},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunks", type=int, choices=range(10, 20_001), default=1026, metavar="10–20000")
    parser.add_argument("--repeats", type=int, choices=range(5, 101), default=20, metavar="5–100")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    result = measure(args.chunks, args.repeats)
    print(json.dumps(result, indent=2))
    arms = result["arms"]
    return int(args.check and arms["aggregate"]["lines_per_response"] * 10 > arms["legacy"]["lines_per_response"])


if __name__ == "__main__":
    raise SystemExit(main())
