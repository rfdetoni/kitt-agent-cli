"""Reproducible signature vs body projection benchmark (no LLM calls).

Run: python -m benchmarks.code_graph
"""
from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path

from kitt.domain.tokens import TokenCounter
from kitt.index.repository import RepositoryIndex


def main():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        functions = []
        for i in range(100):
            lines = [f"def step_{i}(value: int) -> int:"]
            lines += [f"    value += {n}" for n in range(30)]
            lines.append(f"    return step_{i + 1}(value)" if i < 99 else "    return value")
            functions.append("\n".join(lines))
        source = "\n\n".join(functions) + "\n"
        (root / "pipeline.py").write_text(source, encoding="utf-8")
        with RepositoryIndex(root) as index:
            start = time.perf_counter()
            index.build_or_update()
            cold = (time.perf_counter() - start) * 1000
            start = time.perf_counter()
            rows = index.symbol_graph("step_0", direction="downstream", depth=4, limit=20)
            query = (time.perf_counter() - start) * 1000
            signatures = "\n".join(row["signature"] for row in rows)
            body = "\n".join(
                item["content"] for row in rows for item in index.symbol_body(row["qualified_name"])
                if "content" in item
            )
            start = time.perf_counter()
            unchanged = index.build_or_update()
            warm = (time.perf_counter() - start) * 1000
            print(json.dumps({
                "fixture_symbols": 100, "compared_symbols": len(rows),
                "signature_tokens_estimated": TokenCounter.count_tokens(signatures),
                "body_tokens_estimated": TokenCounter.count_tokens(body),
                "graph_projection_tokens_estimated": TokenCounter.count_tokens(
                    json.dumps([{"from": f'{r["source_path"]}::{r["source"]}', "to": f'{r["target_path"]}::{r["target"]}', "signature": r["signature"], "line": r["start_line"]} for r in rows], ensure_ascii=True, separators=(",", ":"))
                ),
                "complete_file_tokens_estimated": TokenCounter.count_tokens(source),
                "cold_index_ms": round(cold, 2), "graph_query_ms": round(query, 2),
                "warm_index_ms": round(warm, 2), "warm_updated": unchanged["updated"],
            }, indent=2))


if __name__ == "__main__":
    main()
