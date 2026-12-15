"""Fresh-process startup measurement for the local first-turn path (v1.1 F5).

Each sample runs in a subprocess so module counts are not polluted by the
parent. Reports median import time / kitt module count for
``kitt.composition.runtime`` and ``kitt.core.turn_processor``, plus
import+build of a full ``KittRuntime`` (the first-turn entry) with
persistence disabled in a temp workspace.

Usage: .venv/bin/python benchmarks/local_startup.py [--samples 5]
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys

_CHILD = r"""
import json, sys, tempfile, time
mode = sys.argv[1]
t0 = time.perf_counter()
if mode == "build":
    from kitt.composition.runtime import KittRuntime
    from kitt.core.runtime_config import RuntimeConfig
    t_import = time.perf_counter()
    with tempfile.TemporaryDirectory() as root:
        runtime = KittRuntime.build(
            root, RuntimeConfig(history_enabled=False, persistence_enabled=False))
        t_build = time.perf_counter()
        runtime.close()
    print(json.dumps({
        "import_ms": (t_import - t0) * 1000,
        "build_ms": (t_build - t_import) * 1000,
        "kitt_modules": sum(1 for m in sys.modules if m.startswith("kitt")),
        "interface_modules": sum(1 for m in sys.modules if m.startswith("kitt.interface")),
        "dreaming_modules": sum(1 for m in sys.modules if m.startswith("kitt.dreaming")),
        "extension_modules": sum(1 for m in sys.modules if m.startswith("kitt.extensions")),
    }))
else:
    __import__(mode)
    print(json.dumps({
        "import_ms": (time.perf_counter() - t0) * 1000,
        "kitt_modules": sum(1 for m in sys.modules if m.startswith("kitt")),
        "interface_modules": sum(1 for m in sys.modules if m.startswith("kitt.interface")),
    }))
"""


def _samples(mode: str, count: int) -> list[dict]:
    rows = []
    for _ in range(count):
        out = subprocess.run(
            [sys.executable, "-c", _CHILD, mode],
            check=True, capture_output=True, text=True, timeout=60,
        )
        rows.append(json.loads(out.stdout.strip().splitlines()[-1]))
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=5)
    args = parser.parse_args()
    report = {}
    for mode in ("kitt.composition.runtime", "kitt.core.turn_processor", "build"):
        rows = _samples(mode, args.samples)
        report[mode] = {
            "samples": rows,
            "median": {
                key: round(statistics.median(row[key] for row in rows), 1)
                for key in rows[0]
            },
        }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
