"""Bounded automatic harness selection from attributable, host-verified outcomes.

Only packaged advisory recipes can be activated. No learned text, shell, tool,
network or permission setting enters the control plane. Real eligible tasks
provide probes, so adaptation never dispatches an extra model request.
"""
from __future__ import annotations

import hashlib
import math
import json
import os
import statistics
from dataclasses import dataclass, replace
from pathlib import Path

from kitt.router.evidence import OutcomeSummary, RoutingTrial, prefer_challenger, profile_key, task_cohort
from kitt.router.features import TaskFeatureExtractor
from kitt.security.private_state import InterProcessFileLock, secure_read_bytes, secure_write_json, workspace_state_dir

# Changes to recipe meanings require a new ABI, not a package-version reset.
ABI = "advisory-1"
RECIPES = {
    "baseline": "",
    "focus": (
        "Use the already observed source evidence. Read only missing paths or ranges, "
        "batch related reads, then make the smallest coherent change and validate it."
    ),
    "proof": (
        "Identify the applicable host verification before editing. Make one coherent "
        "change, run the relevant check and use its actual diagnostic for the next step."
    ),
}
_MAX_COHORTS = 96
_MAX_SAMPLES = 24
_MAX_BYTES = 1024 * 1024
_MIN_SAMPLES = 8


def _hash(value) -> str:
    return hashlib.sha256(repr(value).encode("utf-8")).hexdigest()[:32]


def _rows(value) -> list:
    if not isinstance(value, list):
        return []
    return [r for r in value[-_MAX_SAMPLES:] if (
        isinstance(r, list) and len(r) in (5, 9) and isinstance(r[0], str) and len(r[0]) == 32
        and type(r[1]) is bool and all(type(n) is int and 0 < n <= cap
            for n, cap in zip(r[2:5], (900_000, 128, 10_000_000), strict=True))
        and (len(r) == 5 or (type(r[5]) is int and 0 < r[5] <= 900_000
            and all(type(n) is int and n >= 0 for n in r[6:])
            and r[7] <= r[6] <= 1024 and r[8] <= 1_000_000_000))
    )]


def _summary(rows: list) -> OutcomeSummary | None:
    if not rows:
        return None
    times = [r[2] for r in rows if r[1]]
    return OutcomeSummary(len(rows), len(times), statistics.median(times) if times else None)


def _quality_bad(rows: list) -> bool:
    # A clearly failing probe is quarantined even before the minimum sample
    # count, and is never substituted for the baseline on future tasks.
    return len(rows) >= 3 and all(not row[1] for row in rows[-3:])


def _legacy_promoted(arms: dict) -> str:
    base = [r for r in _rows(arms.get("baseline")) if len(r) == 5]
    candidates = []
    for name in ("focus", "proof"):
        all_rows = _rows(arms.get(name))
        rows = [r for r in all_rows if len(r) == 5]
        count = min(len(base), len(rows))
        if count < _MIN_SAMPLES or _quality_bad(all_rows):
            continue
        compared_base, compared_rows = base[-count:], rows[-count:]
        if not prefer_challenger(_summary(compared_base), _summary(compared_rows)):
            continue
        passed, reference = [r for r in compared_rows if r[1]], [r for r in compared_base if r[1]]
        if not passed or not reference:
            continue
        # No quality or request/token regression to buy a latency gain.
        if any(statistics.median(r[i] for r in passed) > statistics.median(r[i] for r in reference)
               for i in (3, 4)):
            continue
        candidates.append((name, _summary(compared_rows).rate, statistics.median(r[2] for r in passed)))
    return min(candidates, key=lambda r: (-r[1], r[2], r[0]))[0] if candidates else "baseline"


def _measured(rows) -> list:
    return [row for row in _rows(rows) if len(row) == 9]


def _throughput(rows: list) -> float:
    # Include failed attempts in elapsed time: cheap failures are not completed
    # tasks, nor should a long retry disappear from performance accounting.
    return 60_000 * sum(row[1] for row in rows) / sum(row[5] for row in rows) if rows else 0.0


def _wall_mode(arms: dict) -> bool:
    return len(_measured(arms.get("baseline"))) >= _MIN_SAMPLES and any(
        len(_measured(arms.get(name))) >= _MIN_SAMPLES for name in ("focus", "proof")
    )


def _promoted(arms: dict) -> str:
    # Existing histories remain useful until comparable wall receipts exist;
    # never reinterpret a historical model-only timing as elapsed wall time.
    if not _wall_mode(arms):
        return _legacy_promoted(arms)
    baseline = _measured(arms.get("baseline"))
    candidates = []
    for name in ("focus", "proof"):
        rows = _measured(arms.get(name))
        count = min(len(baseline), len(rows))
        if count < _MIN_SAMPLES or _quality_bad(_rows(arms.get(name))):
            continue
        reference, candidate = baseline[-count:], rows[-count:]
        a, b = _summary(reference), _summary(candidate)
        if b.rate < 0.85 or b.rate < a.rate:
            continue
        initial, proposed = _throughput(reference), _throughput(candidate)
        quality_gain = b.wilson_interval()[0] > a.wilson_interval()[1]
        speed_gain = a.rate >= 0.85 and proposed >= initial * 1.20
        if proposed <= initial or not (quality_gain or speed_gain):
            continue
        # Per verified completion, include resources spent on failed trials.
        # If the baseline solved none, use per-attempt resource guardrails.
        denominators = (a.verified, b.verified) if a.verified else (count, count)
        if any(sum(r[i] for r in candidate) * denominators[0] >
               sum(r[i] for r in reference) * denominators[1]
               for i in (3, 4, 6, 7, 8)):
            continue
        candidates.append((name, b.rate, proposed))
    return min(candidates, key=lambda x: (-x[2], -x[1], x[0]))[0] if candidates else "baseline"


class AdaptiveHarness:
    def __init__(self, workspace: str | Path, *, enabled: bool = True):
        self.workspace = workspace
        self.enabled = enabled and os.environ.get("KITT_HARNESS_EVOLUTION", "1") != "0"

    @property
    def path(self) -> Path:
        return workspace_state_dir(self.workspace, "evolution") / "harness-adaptive-v1.json"

    def _load(self) -> dict:
        try:
            value = json.loads(secure_read_bytes(self.path, max_bytes=_MAX_BYTES))
        except FileNotFoundError:
            value = {"schema": 1, "cohorts": {}}
        if not isinstance(value, dict) or value.get("schema") != 1 or not isinstance(value.get("cohorts"), dict):
            raise ValueError("unsupported harness history schema")
        return value

    def choose(self, key: str, turn_id: str) -> str:
        if not self.enabled:
            return "baseline"
        try:
            arms = self._load()["cohorts"].get(key, {})
            if not isinstance(arms, dict) or len(_rows(arms.get("baseline"))) < _MIN_SAMPLES:
                return "baseline"
            winner = _promoted(arms)
            # Stable allocation of real tasks; at most 2/16 exploration
            # buckets plus a baseline control when a challenger is active.
            bucket = int(_hash((key, turn_id))[:8], 16) % 16
            if bucket in (0, 1):
                challenger = ("focus", "proof")[bucket]
                return winner if _quality_bad(_rows(arms.get(challenger))) else challenger
            return "baseline" if bucket == 2 else winner
        except (ValueError, OSError, TypeError, KeyError):
            return "baseline"

    def record(self, key: str, arm: str, turn_id: str, verified: bool, model_ms: float, calls: int, tokens: int,
               *, wall_ms: int | None = None, tool_calls: int = 0, failed_tools: int = 0, cost: float = 0.0):
        if (not self.enabled or arm not in RECIPES or type(verified) is not bool
                or not math.isfinite(model_ms) or not 0 < model_ms <= 900_000
                or type(calls) is not int or not 0 < calls <= 128
                or type(tokens) is not int or not 0 < tokens <= 10_000_000):
            return
        digest = _hash(turn_id)
        row = [digest, verified, max(1, round(model_ms)), calls, tokens]
        if wall_ms is not None:
            if (type(wall_ms) is not int or not 0 < wall_ms <= 900_000
                    or type(tool_calls) is not int or type(failed_tools) is not int
                    or not 0 <= failed_tools <= tool_calls <= 1024
                    or type(cost) not in (int, float) or not math.isfinite(cost) or not 0 <= cost <= 1000):
                return
            row.extend([wall_ms, tool_calls, failed_tools, round(cost * 1_000_000)])
        try:
            path = self.path
            with InterProcessFileLock(path.with_suffix(".lock")):
                data = self._load()
                cohorts = data["cohorts"]
                arms = cohorts.get(key, {})
                if not isinstance(arms, dict):
                    raise ValueError("invalid harness cohort")
                if any(r[0] == digest for values in arms.values() for r in _rows(values)):
                    return
                arms[arm] = [*_rows(arms.get(arm)), row][-_MAX_SAMPLES:]
                # Keep the most recently exercised cohorts; upgrade-compatible
                # records survive release changes and remain bounded.
                cohorts.pop(key, None)
                cohorts[key] = arms
                # JSON is sorted by private_state; use explicit recency below.
                order = [k for k in data.get("order", []) if k in cohorts and k != key]
                order.extend(k for k in cohorts if k not in order and k != key)
                order.append(key)
                for old in order[:-_MAX_COHORTS]:
                    cohorts.pop(old, None)
                data["order"] = order[-_MAX_COHORTS:]
                secure_write_json(path, data, max_bytes=_MAX_BYTES)
        except (ValueError, OSError, TypeError, KeyError):
            return

    def status(self) -> dict:
        try:
            cohorts = self._load()["cohorts"]
            return {"enabled": self.enabled, "abi": ABI, "cohorts": [
                {"id": key, "active": _promoted(arms),
                 "objective": "verified_tasks_per_minute" if _wall_mode(arms) else "legacy_model_time",
                 "samples": {name: len(_rows(arms.get(name))) for name in RECIPES},
                 "wall_samples": {name: len(_measured(arms.get(name))) for name in RECIPES},
                 "observed_tasks_per_minute": {name: round(_throughput(_measured(arms.get(name))), 3)
                     for name in RECIPES if _measured(arms.get(name))}}
                for key, arms in cohorts.items() if isinstance(arms, dict)
            ]}
        except (ValueError, OSError, TypeError, KeyError):
            return {"enabled": self.enabled, "abi": ABI, "cohorts": [], "unavailable": True}


@dataclass
class AdaptiveTrial:
    key: str
    recipe: str
    receipt: RoutingTrial
    goal: bool
    calls: int = 0
    tokens: int = 0
    settled: bool = False
    failed_tools: int = 0

    def observe_model(self, profile, elapsed):
        self.calls += 1
        self.receipt.observe_model(profile, elapsed)

    def observe_tool(self, event):
        self.receipt.observe_tool(event)
        from kitt.core.turn_events import ToolCompleted

        if isinstance(event, ToolCompleted) and not event.success:
            self.failed_tools += 1

    def finish(self, engine: AdaptiveHarness, turn_id: str, outcome: bool | None, *, usage: dict | None = None):
        if self.settled:
            return
        self.settled = True
        if outcome is None or not self.receipt.valid or self.receipt.pending:
            return
        if usage is None:
            engine.record(self.key, self.recipe, turn_id, outcome, self.receipt.model_ms, self.calls, self.tokens)
            return
        # The authoritative wallet includes all tool work, provider retries and
        # the goal's final host verifier. Abstain if observed single-model
        # provenance does not account for every model call (including rescue).
        if (not isinstance(usage, dict) or type(usage.get("model_calls")) is not int
                or usage["model_calls"] != self.calls or usage.get("child_model_calls") != 0
                or usage.get("subagents") != 0 or type(usage.get("duration_ms")) is not int
                or usage["duration_ms"] < 0 or type(usage.get("total_tokens")) is not int
                or usage["total_tokens"] < 0):
            return
        engine.record(self.key, self.recipe, turn_id, outcome, self.receipt.model_ms,
                      self.calls, max(self.tokens, usage["total_tokens"]),
                      wall_ms=max(1, usage["duration_ms"]),
                      tool_calls=usage.get("tool_calls"), failed_tools=self.failed_tools,
                      cost=usage.get("cost"))


def begin_trial(engine: AdaptiveHarness, cmd, task, profile, enabled_tools) -> AdaptiveTrial | None:
    if not engine.enabled or not enabled_tools:
        return None
    principal = getattr(getattr(cmd, "security_context", None), "principal_type", "")
    goal = principal == "GOAL"
    if goal and not getattr(cmd, "harness_goal_trial", False):
        return None
    # Do not broaden the existing route-learning eligibility or record
    # anything for untrusted remote providers, high-risk work or helpers.
    target = replace(cmd, security_context=None) if goal else cmd
    features = TaskFeatureExtractor.from_task(task, prompt=task.original_prompt, explicit_files=cmd.explicit_files)
    cohort = task_cohort(target, features)
    identity = profile_key(profile)
    if not cohort or not identity:
        return None
    key = _hash((ABI, "goal" if goal else "turn", cohort, identity,
                 features.languages, tuple(sorted(enabled_tools))))
    return AdaptiveTrial(key, engine.choose(key, cmd.turn_id), RoutingTrial(cohort, "", identity), goal)


def goal_outcome(result: dict) -> bool | None:
    """Only the independent, isolated host gate can qualify a GOAL trial."""
    if result.get("status") == "BLOCKED" and result.get("block_reason") == "NO_PROGRESS":
        return False
    checks = result.get("contract_checks") or {}
    steps = [row for row in checks.get("steps", []) if isinstance(row, dict)
             and row.get("kind") in {"test", "build", "compile"}
             and row.get("isolated_backend") and row.get("gate_fingerprint")]
    if (result.get("status") == "ITEM_DONE" and checks.get("ok") is True
            and checks.get("workspace_verified") is True
            and steps and all(step.get("passed") is True and step.get("returncode") == 0
                              and step.get("evidence_state") == "OUTCOME_SUPPORTED" for step in steps)):
        return True
    # A failed gate must exhibit a concrete host receipt, not a provider,
    # dependency, sandbox or permission error. Ambiguous cases abstain.
    return None
