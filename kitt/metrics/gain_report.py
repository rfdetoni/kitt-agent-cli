"""RTK-style token savings reports for K.I.T.T. native/structured tools."""
from __future__ import annotations

import json
from typing import Any, Iterable


def estimated_tokens_from_bytes(byte_count: int) -> int:
    """Match RTK's intentionally simple bytes/4 estimation."""
    return max(0, int(byte_count or 0) + 3) // 4


def format_tokens(value: int | float) -> str:
    value = max(0.0, float(value or 0))
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}K"
    return str(int(value))


def format_duration_ms(value: int | float) -> str:
    value = max(0.0, float(value or 0))
    if value >= 60_000:
        return f"{value / 60_000:.1f}m"
    if value >= 1_000:
        return f"{value / 1_000:.1f}s"
    return f"{value:.0f}ms"


def saving_pct(raw_tokens: int, saved_tokens: int) -> float:
    if raw_tokens <= 0:
        return 0.0
    return max(0.0, min(100.0, (saved_tokens / raw_tokens) * 100.0))


def efficiency_bar(percent: float, width: int = 24) -> str:
    percent = max(0.0, min(100.0, float(percent)))
    filled = round((percent / 100.0) * width)
    return "█" * filled + "░" * (width - filled)


def _summary_payload(summary: dict[str, Any]) -> dict[str, Any]:
    raw = int(summary.get("raw", 0) or 0)
    output = int(summary.get("output", 0) or 0)
    saved = int(summary.get("saved", 0) or 0)
    calls = int(summary.get("count", 0) or 0)
    duration = float(summary.get("duration", 0.0) or 0.0)
    pct = saving_pct(raw, saved)
    return {
        "calls": calls,
        "raw_tokens": raw,
        "returned_tokens": output,
        "saved_tokens": saved,
        "saved_percent": round(pct, 1),
        "duration_ms": duration,
        "avg_duration_ms": round(duration / max(1, calls), 1),
    }


def _tool_rows(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized = []
    for row in rows:
        raw = int(row.get("raw", 0) or 0)
        output = int(row.get("output", 0) or 0)
        saved = int(row.get("saved", 0) or 0)
        normalized.append({
            "tool": str(row.get("tool", "unknown")),
            "calls": int(row.get("count", 0) or 0),
            "raw_tokens": raw,
            "returned_tokens": output,
            "saved_tokens": saved,
            "saved_percent": round(saving_pct(raw, saved), 1),
            "duration_ms": float(row.get("duration", 0.0) or 0.0),
        })
    return normalized


def gain_json(repository, conversation_id: str | None = None) -> str:
    payload = {
        "scope": "conversation" if conversation_id else "all",
        "estimation": "utf8_bytes_div_4",
        "summary": _summary_payload(repository.get_gain_summary(conversation_id)),
        "tools": _tool_rows(repository.get_gain_by_tool(conversation_id, limit=50)),
        "daily": repository.get_gain_daily(conversation_id, days=30),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)


def render_gain_dashboard(
    repository,
    conversation_id: str | None = None,
    *,
    include_tools: bool = True,
) -> str:
    summary = _summary_payload(repository.get_gain_summary(conversation_id))
    scope = "Current Conversation" if conversation_id else "All Persisted Sessions"
    pct = summary["saved_percent"]
    lines = [
        f"KITT Token Savings — {scope}",
        "═" * 52,
        f"Tool calls:       {summary['calls']:>10}",
        f"Raw estimate:     {format_tokens(summary['raw_tokens']):>10} tokens",
        f"Returned:         {format_tokens(summary['returned_tokens']):>10} tokens",
        f"Saved:            {format_tokens(summary['saved_tokens']):>10} tokens ({pct:.1f}%)",
        f"Tool time:        {format_duration_ms(summary['duration_ms']):>10}  "
        f"(avg {format_duration_ms(summary['avg_duration_ms'])})",
        f"Efficiency:       {efficiency_bar(pct)} {pct:.1f}%",
    ]
    if include_tools:
        rows = _tool_rows(repository.get_gain_by_tool(conversation_id, limit=10))
        if rows:
            lines += ["", "By tool", "─" * 52]
            for row in rows:
                lines.append(
                    f"{row['tool'][:18]:<18} "
                    f"{format_tokens(row['raw_tokens']):>7} → "
                    f"{format_tokens(row['returned_tokens']):>7}  "
                    f"{format_tokens(row['saved_tokens']):>7} saved "
                    f"{row['saved_percent']:>5.1f}%"
                )
    lines += [
        "",
        "Estimate: UTF-8 bytes/4. Measures KITT tool-output/context",
        "avoidance; it is not an API billing/tokenizer report.",
        "Use: /gain tools | history | daily | graph | all | json | gates",
    ]
    return "\n".join(lines)


def render_gain_tools(repository, conversation_id: str | None = None) -> str:
    rows = _tool_rows(repository.get_gain_by_tool(conversation_id, limit=50))
    if not rows:
        return "KITT Token Savings\nNo tool gain telemetry recorded yet."
    lines = [
        "KITT Token Savings — By Tool",
        "═" * 66,
        f"{'Tool':<20} {'Calls':>6} {'Raw':>9} {'Return':>9} {'Saved':>9} {'Gain':>7}",
        "─" * 66,
    ]
    for row in rows:
        lines.append(
            f"{row['tool'][:20]:<20} {row['calls']:>6} "
            f"{format_tokens(row['raw_tokens']):>9} "
            f"{format_tokens(row['returned_tokens']):>9} "
            f"{format_tokens(row['saved_tokens']):>9} "
            f"{row['saved_percent']:>6.1f}%"
        )
    return "\n".join(lines)


def render_gain_history(repository, conversation_id: str | None = None, limit: int = 20) -> str:
    rows = repository.get_gain_history(conversation_id, limit=limit)
    if not rows:
        return "KITT Token Savings\nNo tool gain history recorded yet."
    lines = [
        "KITT Token Savings — Recent Calls",
        "═" * 76,
        f"{'Tool':<20} {'Raw':>9} {'Return':>9} {'Saved':>9} {'Gain':>7} {'Time':>8}",
        "─" * 76,
    ]
    for row in rows:
        raw = int(row.get("raw", 0) or 0)
        returned = int(row.get("output", 0) or 0)
        saved = int(row.get("saved", 0) or 0)
        lines.append(
            f"{str(row.get('tool', 'unknown'))[:20]:<20} "
            f"{format_tokens(raw):>9} {format_tokens(returned):>9} "
            f"{format_tokens(saved):>9} {saving_pct(raw, saved):>6.1f}% "
            f"{format_duration_ms(row.get('duration', 0)):>8}"
        )
    return "\n".join(lines)


def render_gain_daily(repository, conversation_id: str | None = None, days: int = 30) -> str:
    rows = repository.get_gain_daily(conversation_id, days=days)
    if not rows:
        return "KITT Token Savings\nNo daily gain telemetry recorded yet."
    lines = [
        "KITT Token Savings — Daily",
        "═" * 60,
        f"{'Date':<12} {'Calls':>6} {'Raw':>10} {'Returned':>10} {'Saved':>10} {'Gain':>7}",
        "─" * 60,
    ]
    for row in rows:
        raw = int(row.get("raw", 0) or 0)
        returned = int(row.get("output", 0) or 0)
        saved = int(row.get("saved", 0) or 0)
        lines.append(
            f"{str(row.get('day', '')):<12} {int(row.get('count', 0)):>6} "
            f"{format_tokens(raw):>10} {format_tokens(returned):>10} "
            f"{format_tokens(saved):>10} {saving_pct(raw, saved):>6.1f}%"
        )
    return "\n".join(lines)


def render_gain_graph(repository, conversation_id: str | None = None, days: int = 30) -> str:
    rows = repository.get_gain_daily(conversation_id, days=days)
    if not rows:
        return "KITT Token Savings\nNo daily gain telemetry recorded yet."
    max_saved = max(int(row.get("saved", 0) or 0) for row in rows) or 1
    lines = ["KITT Token Savings — 30 Day Graph", "═" * 58]
    for row in rows:
        saved = int(row.get("saved", 0) or 0)
        width = round((saved / max_saved) * 28)
        lines.append(
            f"{str(row.get('day', '')):<10} "
            f"{'█' * width:<28} {format_tokens(saved):>8}"
        )
    return "\n".join(lines)


def render_gain(
    repository,
    conversation_id: str | None,
    mode: str = "",
) -> str:
    raw_mode = (mode or "").strip().lower()
    parts = raw_mode.split()
    global_scope = "all" in parts or "--all" in parts
    scope = None if global_scope else conversation_id

    wants_json = (
        raw_mode in ("json", "--json")
        or "--json" in parts
        or (
            "--format" in parts
            and parts.index("--format") + 1 < len(parts)
            and parts[parts.index("--format") + 1] == "json"
        )
    )
    if wants_json:
        return gain_json(repository, scope)

    if not parts or parts == ["summary"]:
        return render_gain_dashboard(repository, conversation_id)
    if parts in (["all"], ["--all"]):
        return render_gain_dashboard(repository, None)
    if "tools" in parts or "--tools" in parts or "tool" in parts:
        return render_gain_tools(repository, scope)
    if "history" in parts or "--history" in parts or "recent" in parts:
        return render_gain_history(repository, scope)
    if "daily" in parts or "--daily" in parts or "day" in parts:
        return render_gain_daily(repository, scope)
    if "graph" in parts or "--graph" in parts or "chart" in parts:
        return render_gain_graph(repository, scope)
    if "gates" in parts or "--gates" in parts:
        # Explicit opt-in: runs the local benchmark + startup probes
        # (seconds); never part of the default dashboard.
        return render_local_gates()

    return (
        "Usage: /gain [tools|history|daily|graph|all|json|gates]\n"
        "RTK-style flags also work: --graph --history --daily --all --format json."
    )


# --- F6 local-first regression gates -----------------------------------------
#
# Executable ceilings for the v1.1 local-first wins, run locally (and in
# CI via the documented command) instead of trusting prose numbers:
#
#   .venv/bin/python -m kitt.metrics.gain_report          # text, exit 0/1
#   .venv/bin/python -m kitt.metrics.gain_report --json
#
# Gates: (a) frozen-prefix hash stable within turns and under a tight
# (4k) budget vs the 16k loadout; (b) local_turn benchmark input/prefill
# ceilings for the packed turn on the restricted and text routes;
# (c) startup import/module budgets from the F5 measurements (fresh
# subprocesses); (d) zero malformed frames on the restricted route,
# including the tiny tier. Ceilings sit ~5% above the measured values
# so noise passes and regressions fail. The restricted route is the
# shell-first wire (schema-enforced shell/final envelope) since 2.1.0;
# its ceilings were re-measured when the benchmark caught up with that
# route (packed input 10,171 -> 6,947, prefill 4,627 -> 3,603: no tool
# definitions in the frozen prefix, one batched script per pack). This
# is a repo-local developer gate: it imports benchmarks/local_turn.py
# from the checkout.

LOCAL_GATE_CEILINGS = {
    "restricted_packed_input_tokens": 7_300,     # measured 6,947 (shell)
    "restricted_packed_prefill_tokens": 3_800,   # measured 3,603 (shell)
    "text_packed_input_tokens": 10_900,          # measured 10,340
    "text_packed_prefill_tokens": 4_900,         # measured 4,648
    "composition_import_kitt_modules": 10,       # measured 3
    "runtime_build_kitt_modules": 300,           # measured 289 (this probe)
    "cli_help_kitt_modules": 60,                 # measured 10 (exclusive)
    "cli_help_wall_ms": 300,                     # measured ~89 (exclusive)
}


def _default_benchmark_runner() -> dict[str, Any]:
    """Run the deterministic local-turn benchmark on both routes."""
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from benchmarks.local_turn import (
        _TASK, build_request, prefix_sha256, run_benchmark,
    )

    tight = {}
    for mode in ("restricted", "text"):
        hashes = {
            prefix_sha256(
                (req := build_request(_TASK, mode=mode, window=window))["system"],
                req["tool_definitions"])
            for window in (4096, 16384)
        }
        tight[mode] = sorted(hashes)
    return {
        "restricted": run_benchmark(mode="restricted"),
        "text": run_benchmark(mode="text"),
        "tight_budget_prefix_hashes": tight,
    }


_STARTUP_PROBE = r"""
import json, sys, tempfile, time
mode = sys.argv[1]
t0 = time.perf_counter()
if mode == "composition":
    import kitt.composition.runtime  # noqa: F401
    print(json.dumps({"kitt_modules": sum(
        1 for m in sys.modules if m == "kitt" or m.startswith("kitt."))}))
elif mode == "build":
    from kitt.composition.runtime import KittRuntime
    from kitt.core.runtime_config import RuntimeConfig
    with tempfile.TemporaryDirectory() as root:
        runtime = KittRuntime.build(
            root, RuntimeConfig(history_enabled=False,
                                persistence_enabled=False))
        runtime.close()
    mods = [m for m in sys.modules if m == "kitt" or m.startswith("kitt.")]
    print(json.dumps({
        "kitt_modules": len(mods),
        "interface_modules": sum(m.startswith("kitt.interface") for m in mods),
        "dreaming_modules": sum(m.startswith("kitt.dreaming") for m in mods),
        "extension_modules": sum(m.startswith("kitt.extensions") for m in mods),
        "prompt_toolkit": "prompt_toolkit" in sys.modules,
    }))
elif mode == "help":
    import contextlib, io
    from kitt.interface.cli.main import main
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            main(["--help"])
    except SystemExit as exc:
        assert exc.code in (None, 0)
    print(json.dumps({
        "wall_ms": (time.perf_counter() - t0) * 1000,
        "kitt_modules": sum(
            1 for m in sys.modules if m == "kitt" or m.startswith("kitt.")),
    }))
"""


def _default_startup_runner() -> dict[str, Any]:
    """Fresh-subprocess startup probes (module counts are exact)."""
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    results = {}
    for mode in ("composition", "build", "help"):
        proc = subprocess.run(
            [sys.executable, "-c", _STARTUP_PROBE, mode],
            capture_output=True, text=True, cwd=root, timeout=120)
        if proc.returncode != 0:
            raise RuntimeError(
                f"startup probe {mode} failed: {proc.stderr[-400:]}")
        results[mode] = json.loads(proc.stdout.strip().splitlines()[-1])
    return results


def run_local_gates(*, benchmark_runner=None, startup_runner=None) -> dict[str, Any]:
    """Evaluate every local-first gate; runners are injectable for tests."""
    ceilings = LOCAL_GATE_CEILINGS
    gates: list[dict[str, Any]] = []

    def gate(name: str, ok: bool, measured: Any, ceiling: Any) -> None:
        gates.append({"name": name, "ok": bool(ok),
                      "measured": measured, "ceiling": ceiling})

    bench = (benchmark_runner or _default_benchmark_runner)()
    restricted, text = bench["restricted"], bench["text"]
    tight = bench.get("tight_budget_prefix_hashes", {})

    stable = all(
        scenario["prefix_stable_within_turn"]
        and len(scenario["prefix_sha256"]) == 1
        for run in (restricted, text)
        for scenario in (run["main_turn"], run["discovery_packed"]))
    tight_ok = bool(tight) and all(len(hashes) == 1 for hashes in tight.values())
    gate("prefix_hash_stable", stable and tight_ok,
         {"within_turn": stable, "tight_budget_4k_vs_16k": tight_ok},
         "single sha256(system+tools)")

    for route, run in (("restricted", restricted), ("text", text)):
        packed = run["discovery_packed"]
        gate(f"{route}_packed_input_tokens",
             packed["input_tokens_total"] <= ceilings[f"{route}_packed_input_tokens"],
             packed["input_tokens_total"],
             ceilings[f"{route}_packed_input_tokens"])
        gate(f"{route}_packed_prefill_tokens",
             packed["prefill_charged_total"] <= ceilings[f"{route}_packed_prefill_tokens"],
             packed["prefill_charged_total"],
             ceilings[f"{route}_packed_prefill_tokens"])

    malformed = (
        restricted["main_turn"]["malformed_frames"]
        + restricted["discovery_packed"]["malformed_frames"]
        + restricted["tiny"]["restricted_packed"]["malformed_frames"])
    gate("restricted_malformed_frames", malformed == 0, malformed, 0)

    strata = restricted.get("rustingstrata") or {}
    strata_malformed = (
        (strata.get("restricted_packed") or {}).get("malformed_frames"))
    gate("rustingstrata_restricted_malformed_frames",
         strata_malformed == 0, strata_malformed, 0)
    preserved = strata.get("think_preserved_prefill_total")
    stripped = strata.get("think_stripped_prefill_total")
    gate("rustingstrata_think_preserved_prefill",
         isinstance(preserved, int) and isinstance(stripped, int)
         and preserved < stripped
         and strata.get("parked_evictions") == 0
         and strata.get("id_slot_sent") is False,
         {"preserved": preserved, "stripped": stripped,
          "parked_evictions": strata.get("parked_evictions")},
         "preserved < stripped, no evictions, no id_slot")

    startup = (startup_runner or _default_startup_runner)()
    gate("composition_import_kitt_modules",
         startup["composition"]["kitt_modules"]
         <= ceilings["composition_import_kitt_modules"],
         startup["composition"]["kitt_modules"],
         ceilings["composition_import_kitt_modules"])
    build = startup["build"]
    gate("runtime_build_kitt_modules",
         build["kitt_modules"] <= ceilings["runtime_build_kitt_modules"],
         build["kitt_modules"], ceilings["runtime_build_kitt_modules"])
    forbidden = {key: build[key] for key in (
        "interface_modules", "dreaming_modules", "extension_modules",
        "prompt_toolkit")}
    gate("runtime_build_no_optional_subsystems",
         not any(forbidden.values()), forbidden, "all zero/absent")
    gate("cli_help_kitt_modules",
         startup["help"]["kitt_modules"] < ceilings["cli_help_kitt_modules"],
         startup["help"]["kitt_modules"],
         f"<{ceilings['cli_help_kitt_modules']}")
    gate("cli_help_wall_ms",
         startup["help"]["wall_ms"] < ceilings["cli_help_wall_ms"],
         round(float(startup["help"]["wall_ms"]), 1),
         f"<{ceilings['cli_help_wall_ms']}")

    return {"ok": all(g["ok"] for g in gates), "gates": gates}


def render_local_gates(**kwargs: Any) -> str:
    report = run_local_gates(**kwargs)
    lines = ["KITT local-first gates (v1.1 F6)"]
    for gate_row in report["gates"]:
        mark = "PASS" if gate_row["ok"] else "FAIL"
        lines.append(
            f"[{mark}] {gate_row['name']}: "
            f"measured={gate_row['measured']} ceiling={gate_row['ceiling']}")
    lines.append("OK" if report["ok"] else "FAILED")
    return "\n".join(lines)


def _gates_main(argv: list[str] | None = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if "--json" in args:
            report = run_local_gates()
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return 0 if report["ok"] else 1
        text = render_local_gates()
    except Exception as exc:  # gate infrastructure failure is a failure
        print(f"local gates error: {exc}")
        return 1
    print(text)
    return 0 if text.endswith("\nOK") else 1


if __name__ == "__main__":
    raise SystemExit(_gates_main())
