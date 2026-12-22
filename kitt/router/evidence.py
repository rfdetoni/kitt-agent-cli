"""Conservative, bounded routing evidence from attributable host outcomes.

The policy never probes a model or overrides a route's eligibility. Store only
opaque profile/turn identifiers, aggregate outcomes, and observed model time.
"""
from __future__ import annotations

import hashlib
import math
import re
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path

from kitt.core.turn_command import execution_profile_id
from kitt.core.turn_events import ToolCompleted, ToolStarted
from kitt.domain.local_model import is_local_profile
from kitt.domain.tool_effects import is_file_mutation
from kitt.security.private_state import locked_json_update, secure_read_json, workspace_state_dir

_MIN_SAMPLES = 8
_MAX_SAMPLES = 24
_MAX_KEYS = 64
_MAX_FILE_BYTES = 256 * 1024
_MAX_AGE_SECONDS = 14 * 24 * 60 * 60
_MAX_MODEL_MS = 900_000
_KEY = re.compile(r"[0-9a-f]{32}\Z")
_EXECUTION_INTENTS = {"IMPLEMENT", "DEBUG", "REFACTOR"}
_FILE_REPORT_OPERATIONS = {"plan.verify", "project.build", "project.test"}
_UNTRACKED_MUTATIONS = {
    "run_command", "execute_command", "process.run", "process.start",
    "process.stdin", "flow.execute", "program.execute", "child_spawn",
    "children.spawn", "plan.dispatch", "plan.dispatch_ready", "mcp.call",
}


def _digest(value) -> str:
    return hashlib.sha256(repr(value).encode("utf-8")).hexdigest()[:32]


def task_cohort(cmd, features) -> str | None:
    principal = str(getattr(getattr(cmd, "security_context", None), "principal_type", "") or "").upper()
    if (
        getattr(cmd, "mode", None) != "auto" or getattr(cmd, "dry_run", False)
        or getattr(cmd, "no_history", False) or getattr(cmd, "attachments", None)
        or getattr(cmd, "approval_grant", None) or getattr(cmd, "agent_role", None)
        or getattr(cmd, "rescue_retry_profile", None) or principal not in {"", "USER"}
        or features.intent not in _EXECUTION_INTENTS or not features.requires_validation
        or features.confidence < 0.65 or features.cross_module
        or features.risk not in {"LOW", "MEDIUM"} or features.complexity not in {"LOW", "MEDIUM"}
        or not 0 < features.expected_context_tokens <= 8192
    ):
        return None
    size = next(limit for limit in (1024, 4096, 8192) if features.expected_context_tokens <= limit)
    return f"{features.intent}:{features.complexity}:{features.risk}:{size}"


def profile_key(profile) -> str | None:
    if profile is None or not is_local_profile(profile):
        return None
    identity = tuple(getattr(profile, name, None) for name in (
        "quantization", "wire_format", "tier", "context_window", "discovered_context_window",
        "temperature", "think", "action_rounds_think_off", "top_p", "repeat_penalty", "seed",
        "supports_tools", "supports_json", "supports_grammar", "trust_local_network",
    ))
    return _digest((execution_profile_id(profile), identity))


def comparable_profiles(first, second) -> bool:
    """No adaptive cross-origin, egress, wire, credential, or tool-mode change."""
    if not profile_key(first) or not profile_key(second):
        return False
    fields = ("backend", "protocol", "base_url", "credential_ref", "api_key",
              "wire_format", "trust_local_network", "supports_tools", "supports_json")
    return all(getattr(first, name, None) == getattr(second, name, None) for name in fields)


@dataclass(frozen=True)
class OutcomeSummary:
    count: int
    verified: int
    median_model_ms: float | None

    @property
    def rate(self) -> float:
        return self.verified / self.count

    def wilson_interval(self) -> tuple[float, float]:
        # Two-sided 90% interval; unlike a raw rate, 8/8 isn't treated as 100% certain.
        z = 1.645
        n, p = self.count, self.rate
        center = (p + z * z / (2 * n)) / (1 + z * z / n)
        margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
        return center - margin, center + margin


def prefer_challenger(baseline: OutcomeSummary | None, challenger: OutcomeSummary | None) -> str | None:
    if (baseline is None or challenger is None
            or min(baseline.count, challenger.count) < _MIN_SAMPLES or challenger.rate < 0.85):
        return None
    if challenger.wilson_interval()[0] > baseline.wilson_interval()[1]:
        return "higher verified completion rate"
    if (baseline.rate >= 0.85 and challenger.rate >= baseline.rate
            and challenger.count >= baseline.count
            and baseline.median_model_ms is not None and challenger.median_model_ms is not None
            and challenger.median_model_ms <= baseline.median_model_ms * 0.80
            and baseline.median_model_ms - challenger.median_model_ms >= 100):
        return "at least 20% lower observed median model time without lower verified completion"
    return None


def _samples(rows, now: int) -> list[list]:
    if not isinstance(rows, list):
        return []
    valid = []
    for row in rows[-_MAX_SAMPLES:]:
        if not isinstance(row, list) or len(row) != 4:
            continue
        turn, verified, elapsed, stamp = row
        if (isinstance(turn, str) and _KEY.fullmatch(turn)
                and type(verified) is bool and type(elapsed) is int and 0 < elapsed <= _MAX_MODEL_MS
                and type(stamp) is int and now - _MAX_AGE_SECONDS <= stamp <= now):
            valid.append(row)
    return valid


class RouteEvidenceStore:
    def __init__(self, workspace: str | Path, *, enabled: bool):
        self.workspace = workspace
        self.enabled = enabled
        self._path: Path | None = None

    def _resolve_path(self) -> Path | None:
        if not self.enabled:
            return None
        if self._path is None:
            self._path = workspace_state_dir(self.workspace) / "routing-evidence-v1.json"
        return self._path

    def summarize(self, cohort: str, keys: tuple[str, ...]) -> dict[str, OutcomeSummary]:
        try:
            path = self._resolve_path()
            if path is None:
                return {}
            data = secure_read_json(path, default={}, max_bytes=_MAX_FILE_BYTES)
            if not isinstance(data, dict):
                return {}
            now = int(time.time())
            summaries = {}
            for key in keys:
                rows = _samples(data.get(_digest((cohort, key))), now)
                if len(rows) >= _MIN_SAMPLES:
                    successes = [row[2] for row in rows if row[1]]
                    summaries[key] = OutcomeSummary(len(rows), len(successes), statistics.median(successes) if successes else None)
            return summaries
        except Exception:
            # Missing/malformed/private state never prevents routing.
            return {}

    def record(self, cohort: str, key: str, turn_id: str, verified: bool, model_ms: float) -> None:
        if not math.isfinite(model_ms) or not 0 < model_ms <= _MAX_MODEL_MS:
            return
        try:
            path = self._resolve_path()
            if path is None:
                return
            entry = _digest((cohort, key))
            turn = _digest(turn_id)
            now = int(time.time())
            with locked_json_update(path, default={}, max_bytes=_MAX_FILE_BYTES) as data:
                if not isinstance(data, dict):
                    return
                for old in tuple(data):
                    rows = _samples(data[old], now)
                    if _KEY.fullmatch(old) and rows:
                        data[old] = rows
                    else:
                        del data[old]
                rows = data.get(entry, [])
                if not any(row[0] == turn for row in rows):
                    data[entry] = [*rows, [turn, verified, max(1, round(model_ms)), now]][-_MAX_SAMPLES:]
                while len(data) > _MAX_KEYS:
                    oldest = min(data, key=lambda item: (data[item][-1][3], item == entry, item))
                    del data[oldest]
        except Exception:
            return


def _verification_outcome(metadata: dict, operation: str, success: bool) -> bool | None:
    if operation in {"project.build", "project.test"}:
        receipt = metadata.get("project_verification")
        sandbox = metadata.get("sandbox")
        if (isinstance(receipt, dict) and receipt.get("source") == "registered_project_gate"
                and isinstance(sandbox, dict) and sandbox.get("strong") is True
                and sandbox.get("network_isolated") is True
                and type(metadata.get("returncode")) is int and metadata.get("cancelled") is False
                and metadata.get("timed_out") is False):
            if receipt.get("state") == "OUTCOME_SUPPORTED" and success and metadata["returncode"] == 0:
                return True
        # An unclassified exit code could be infrastructure, not an agent error.
        return None
    receipt = metadata.get("verification")
    if not isinstance(receipt, dict):
        return None
    if operation == "plan.verify":
        return True if (success and receipt.get("ok") is True and receipt.get("status") == "PASS"
                        and receipt.get("workspace_verified") is True) else None
    diagnostics = receipt.get("diagnostics")
    if (receipt.get("ok") is False and receipt.get("status") == "FAIL"
            and isinstance(diagnostics, list)
            and any(isinstance(item, dict) and item.get("ok") is False
                    and isinstance(item.get("path"), str) and item["path"] not in ("", "<project>")
                    for item in diagnostics)):
        # A concrete changed-file diagnostic, not a policy/environment failure.
        return False
    steps = receipt.get("steps")
    if (success and receipt.get("ok") is True and receipt.get("status") == "PASS"
            and isinstance(steps, list)
            and any(isinstance(step, dict) and step.get("kind") in {"build", "compile", "test"}
                    and step.get("passed") is True and type(step.get("returncode")) is int
                    and step["returncode"] == 0 for step in steps)):
        return True
    return None  # syntax alone, skipped checks, and generic tool success aren't outcomes


@dataclass
class RoutingTrial:
    cohort: str
    profile_name: str
    profile_key: str
    model_ms: float = 0.0
    valid: bool = True
    mutations: int = 0
    outcome: bool | None = None
    pending: dict[str, tuple[str, bool]] = field(default_factory=dict)

    def observe_model(self, profile, model_ms: float) -> None:
        if profile_key(profile) != self.profile_key or not 0 < model_ms <= _MAX_MODEL_MS:
            self.valid = False  # actual fallback or unbounded sample; no partial attribution
        else:
            self.model_ms += model_ms

    def observe_tool(self, event: ToolStarted | ToolCompleted) -> None:
        if isinstance(event, ToolStarted):
            args = event.args if isinstance(event.args, dict) else {}
            operation = str(args.get("operation") or event.tool_name) if event.tool_name == "kitt_runtime" else event.tool_name
            mutation = is_file_mutation(event.tool_name, args)
            if operation in _UNTRACKED_MUTATIONS:
                # A later registered full check can establish a new outcome;
                # an arbitrary successful process itself never does.
                self.outcome = None
            if event.call_id and (mutation or operation in _FILE_REPORT_OPERATIONS):
                if len(self.pending) < 16:
                    self.pending[event.call_id] = operation, mutation
                else:
                    self.valid = False
            return
        call = self.pending.pop(event.call_id, None)
        if call is None:
            return
        operation, mutation = call
        metadata = event.metadata if isinstance(event.metadata, dict) else {}
        if mutation and event.success and metadata.get("created") is not False:
            self.mutations += 1
        self.outcome = _verification_outcome(metadata, operation, event.success)
        report = metadata.get("verification")
        if (mutation and self.outcome is True and self.mutations > 1
                and (not isinstance(report, dict) or report.get("workspace_verified") is not True)):
            self.outcome = None  # later targeted checks do not prove earlier paths remain correct

    def terminal_outcome(self, state: str, event) -> bool | None:
        if not self.valid or self.pending or not 0 < self.model_ms <= _MAX_MODEL_MS:
            return None
        if state == "COMPLETED" and self.mutations > 0 and self.outcome is True:
            edit = getattr(event, "edit_result", None)
            if edit is None:  # unobserved final patch could invalidate the check; abstain
                return True
        if state in {"FAILED", "BLOCKED"} and self.outcome is False:
            return False
        return None
