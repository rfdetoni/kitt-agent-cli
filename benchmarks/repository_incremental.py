#!/usr/bin/env python3
"""Measure KITT index hot paths on a disposable, reproducible Python graph."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import statistics
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from kitt.index.repository import RepositoryIndex
from kitt.security.workspace_fs import WorkspaceFileSystem


def measure(file_count: int, repeats: int) -> dict:
    with TemporaryDirectory(prefix="kitt-index-bench-") as raw:
        root = Path(raw)
        subprocess.run(["git", "init", "--quiet", str(root)], check=True)
        (root / "pyproject.toml").write_text('[project]\nname="synthetic_fixture"\n')
        (root / "shared.py").write_text("def shared():\n    return 1\n")
        for i in range(file_count):
            (root / f"src_{i:05d}.py").write_text(f"def consumer_{i}():\n    return shared() + 1\n")
        probe = Counter()
        counters = (
            (WorkspaceFileSystem, "stat_regular"),
            (WorkspaceFileSystem, "read_prefix"),
            (WorkspaceFileSystem, "read"),
            (RepositoryIndex, "_rebuild_reference_edges_locked"),
            (RepositoryIndex, "_refresh_reference_edges_for_sources_locked"),
        )

        def count(owner, name):
            method = getattr(owner, name)

            def invoke(obj, *args, **kwargs):
                probe[name] += 1
                return method(obj, *args, **kwargs)
            return patch.object(owner, name, invoke)

        runs: dict[str, list[dict]] = {}
        with RepositoryIndex(root) as index:
            from contextlib import ExitStack
            with ExitStack() as stack:
                for owner, name in counters:
                    stack.enter_context(count(owner, name))

                def sample(label, run, expected):
                    probe.clear()
                    start = perf_counter()
                    stats = run()
                    elapsed = perf_counter() - start
                    if stats["updated"] != expected:
                        raise RuntimeError(f"{label} updated {stats['updated']}, expected {expected}")
                    runs.setdefault(label, []).append({"ms": elapsed * 1000, **{name: probe[name] for _, name in counters}})

                def rewrite(i, value):
                    path = root / f"src_{i:05d}.py"
                    path.write_text(f"def consumer_{i}():\n    return shared() + {value}\n")
                    return path.name

                sample("cold", index.build_or_update, file_count + 2)
                for repeat in range(repeats):
                    sample("unchanged", index.build_or_update, 0)
                    rewrite(file_count - 1, repeat + 200)
                    sample("opaque_one_edit", index.build_or_update, 1)
                    targets = [rewrite(i, repeat + 300) for i in range(min(file_count - 1, 64))]
                    sample("targeted_batch", lambda: index.update_paths(targets), len(targets))

                # Assert the graph understood the dependencies in both implementations.
                if len(index.graph.rev_adj.get("shared.py", [])) != file_count:
                    raise RuntimeError("synthetic graph missing callers")

    return {"files": file_count + 2, "repeats": repeats, "stages": {
        stage: {("p50_ms" if k == "ms" else k): statistics.median(row[k] for row in rows)
                for k in rows[0]}
        for stage, rows in runs.items()
    }}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=2500, choices=range(2, 20000), metavar="2..19999")
    parser.add_argument("--repeats", type=int, default=5, choices=range(1, 21), metavar="1..20")
    a = parser.parse_args()
    print(json.dumps(measure(a.files, a.repeats), indent=2))


if __name__ == "__main__":
    main()
