"""Compare paired live coding-trial receipts; never substitute missing measurements."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
from statistics import median
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kitt.security.credentials import atomic_write_secure

# Up to 100 scenarios retain bounded host/model timelines and observations.
MAX_REPORT_BYTES = 2 * 1024 * 1024
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_LABEL = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field in benchmark receipt")
        result[key] = value
    return result


def load_report(path: Path) -> dict:
    with path.open("rb") as source:
        raw = source.read(MAX_REPORT_BYTES + 1)
    if len(raw) > MAX_REPORT_BYTES:
        raise ValueError("Benchmark receipt exceeds size limit")
    report = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(report, dict):
        raise ValueError("Expected benchmark receipt object")
    return report


def _int(value, minimum=0):
    return type(value) is int and minimum <= value <= 10**10


def _number(value):
    return type(value) in (int, float) and 0 < value <= 10**10 and math.isfinite(value)


def _identity(report):
    if (report.get("benchmark_schema") != "kitt-small-model/2" or report.get("mode") != "live"
            or report.get("identity_scope") != "operator_declared"
            or not isinstance(report.get("model_sha256"), str) or not _SHA.fullmatch(report["model_sha256"])
            or not isinstance(report.get("environment_id"), str) or not _LABEL.fullmatch(report["environment_id"])
            or report.get("cache_condition") not in {"cold", "warm"}
            or not _int(report.get("context_window"), 1)
            or report.get("wire_format") != "shell" or not isinstance(report.get("model"), str)
            or not report["model"] or len(report["model"]) > 256):
        raise ValueError("Comparison requires live matched checkpoint/environment/cache receipts (schema v2; controlled cache)")
    return tuple(report[name] for name in ("model", "model_sha256", "environment_id", "cache_condition", "context_window", "wire_format"))


def _rows(report, minimum):
    repeats = report.get("repeats")
    rows = report.get("scenarios")
    if not _int(repeats, minimum) or repeats > 20 or not isinstance(rows, list) or not 1 <= len(rows) <= 400:
        raise ValueError("Insufficient or oversized repeated scenario panel")
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid scenario row")
        name, repetition, fixture = row.get("scenario"), row.get("repetition"), row.get("fixture_sha256")
        protocol = row.get("trial_protocol_sha256")
        if (not isinstance(name, str) or not _LABEL.fullmatch(name) or not _int(repetition, 1)
                or repetition > repeats or not isinstance(fixture, str) or not _SHA.fullmatch(fixture)
                or not isinstance(protocol, str) or not _SHA.fullmatch(protocol)
                or type(row.get("passed")) is not bool):
            raise ValueError("Invalid scenario identity or outcome")
        key = (name, repetition)
        if key in result:
            raise ValueError("Duplicate scenario repetition")
        result[key] = row
    for name in {name for name, _ in result}:
        panel = [row for (n, _), row in result.items() if n == name]
        if len(panel) != repeats or len({(row["fixture_sha256"], row["trial_protocol_sha256"]) for row in panel}) != 1:
            raise ValueError("Incomplete repetitions or changed fixture")
    return result


def _verified(row):
    return (row.get("passed") is True and row.get("unchanged_tests") is True
            and row.get("validation_strong_network_isolated") is True
            and row.get("terminal_event") == "TurnCompleted"
            and type(row.get("blocked_off_profile_requests")) is int
            and row["blocked_off_profile_requests"] == 0
            and _int(row.get("wire_model_calls"), 1))


def _metrics(row):
    if (not _verified(row) or not _number(row.get("verified_wall_ms"))
            or row.get("complete_measured_usage") is not True
            or not _int(row.get("runtime_direct_model_calls"), 1)
            or row["runtime_direct_model_calls"] != row["wire_model_calls"]
            or not _int(row.get("measured_prompt_tokens"), 1)
            or not _int(row.get("measured_completion_tokens"), 1)):
        return None
    return {"verified_wall_ms": row["verified_wall_ms"], "requests": row["wire_model_calls"],
            "prompt_tokens": row["measured_prompt_tokens"], "completion_tokens": row["measured_completion_tokens"]}


def compare(baseline: dict, candidate: dict, *, minimum_repeats=5, max_regression_pct=10.0) -> dict:
    if not _int(minimum_repeats, 3) or minimum_repeats > 20 or not _number(max_regression_pct) or max_regression_pct > 50:
        raise ValueError("Minimum 3..20 repeats, tolerance >0..50 percent")
    if _identity(baseline) != _identity(candidate):
        raise ValueError("Model, checkpoint, environment, cache, context or wire format differs")
    a, b = _rows(baseline, minimum_repeats), _rows(candidate, minimum_repeats)
    if a.keys() != b.keys() or any((a[k]["fixture_sha256"], a[k]["trial_protocol_sha256"]) !=
                (b[k]["fixture_sha256"], b[k]["trial_protocol_sha256"]) for k in a):
        raise ValueError("Different fixtures, task protocol or scenario repetitions")
    scenarios = []
    for name in sorted({name for name, _ in a}):
        keys = [k for k in sorted(a) if k[0] == name]
        ac, bc = sum(_verified(a[k]) for k in keys), sum(_verified(b[k]) for k in keys)
        ma, mb = [_metrics(a[k]) for k in keys], [_metrics(b[k]) for k in keys]
        comparable = all(x is not None for x in (*ma, *mb))
        metrics = None
        if comparable:
            metrics = {}
            for metric in ma[0]:
                left, right = median(x[metric] for x in ma), median(x[metric] for x in mb)
                change = (right / left - 1) * 100
                metrics[metric] = {"baseline_median": left, "candidate_median": right,
                                   "change_pct": round(change, 3), "nonregressed": change <= max_regression_pct}
        scenarios.append({"scenario": name, "repetitions": len(keys), "baseline_verified": ac,
                          "candidate_verified": bc, "quality_nonregressed": bc >= ac,
                          "all_verified": ac == bc == len(keys), "metrics": metrics})
    quality = all(s["quality_nonregressed"] for s in scenarios)
    complete = all(s["all_verified"] and s["metrics"] is not None for s in scenarios)
    performance = all(m["nonregressed"] for s in scenarios for m in s["metrics"].values()) if complete else None
    return {"schema": "kitt-small-model-qualification/1", "model": baseline["model"],
            "identity_scope": "operator_declared_not_hardware_attested", "cache_condition": baseline["cache_condition"],
            "quality_nonregressed": quality, "performance_comparable": complete,
            "performance_nonregressed": performance, "passed": quality and performance is True,
            "max_allowed_regression_pct": max_regression_pct,
            "scenarios": scenarios}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--minimum-repeats", type=int, default=5)
    parser.add_argument("--max-regression-pct", type=float, default=10.0)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        result = compare(load_report(args.baseline), load_report(args.candidate),
                         minimum_repeats=args.minimum_repeats, max_regression_pct=args.max_regression_pct)
        encoded = json.dumps(result, indent=2) + "\n"
        if args.output:
            atomic_write_secure(args.output, encoded)
        print(encoded, end="")
        return 0 if result["passed"] else 1
    except (ValueError, OSError, RecursionError) as exc:
        print(f"Qualification unavailable: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
