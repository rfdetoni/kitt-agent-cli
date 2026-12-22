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
        isinstance(r, list) and len(r) == 5 and isinstance(r[0], str) and len(r[0]) == 32
        and type(r[1]) is bool and all(type(n) is int and n > 0 for n in r[2:])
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


def _promoted(arms: dict) -> str:
    base = _rows(arms.get("baseline"))
    candidates = []
    for name in ("focus", "proof"):
        rows = _rows(arms.get(name))
        count = min(len(base), len(rows))
        if count < _MIN_SAMPLES or _quality_bad(rows):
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

    def record(self, key: str, arm: str, turn_id: str, verified: bool, model_ms: float, calls: int, tokens: int):
        if (not self.enabled or arm not in RECIPES or type(verified) is not bool
                or not math.isfinite(model_ms) or not 0 < model_ms <= 900_000
                or type(calls) is not int or not 0 < calls <= 128
                or type(tokens) is not int or not 0 < tokens <= 10_000_000):
            return
        digest = _hash(turn_id)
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
                arms[arm] = [*_rows(arms.get(arm)), [digest, verified, max(1, round(model_ms)), calls, tokens]][-_MAX_SAMPLES:]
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
                 "samples": {name: len(_rows(arms.get(name))) for name in RECIPES}}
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

    def observe_model(self, profile, elapsed):
        self.calls += 1
        self.receipt.observe_model(profile, elapsed)

    def finish(self, engine: AdaptiveHarness, turn_id: str, outcome: bool | None):
        if self.settled:
            return
        self.settled = True
        if outcome is not None and self.receipt.valid and not self.receipt.pending:
            engine.record(self.key, self.recipe, turn_id, outcome, self.receipt.model_ms, self.calls, self.tokens)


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
