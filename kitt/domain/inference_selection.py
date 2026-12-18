"""Pure deterministic server selection and capacity reservation for KITT Inference."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_MAX_SAMPLE_AGE_MS = 60_000.0
DEFAULT_NEW_TOKENS = 1000
DEFAULT_OUTPUT_TOKENS = 100


@dataclass(frozen=True)
class InferenceCandidate:
    name: str
    origin: str
    server_id: Optional[str] = None
    boot_id: Optional[str] = None
    priority: int = 100
    enabled: bool = True
    auto_allowed: bool = True
    trusted: bool = False
    has_credential: bool = False
    contract_ok: bool = True
    circuit_open: bool = False
    status: str = "ready"
    loaded_model: Optional[str] = None
    available_models: Tuple[str, ...] = ()
    model_fingerprint: Optional[str] = None
    context_window: Optional[int] = None
    capabilities: Tuple[str, ...] = ()
    allowed_workspaces: Tuple[str, ...] = ()
    allowed_models: Tuple[str, ...] = ()
    active: Optional[int] = None
    capacity: Optional[int] = None
    queued: Optional[int] = None
    estimated_wait_ms: Optional[float] = None
    rtt_ms: Optional[float] = None
    prefill_tps: Optional[float] = None
    decode_tps: Optional[float] = None
    sample_age_ms: Optional[float] = None


@dataclass(frozen=True)
class CandidateDiagnostic:
    name: str
    origin: str
    eligible: bool
    reason: str
    estimated_seconds: Optional[float] = None


@dataclass(frozen=True)
class SelectionOutcome:
    selected: Optional[InferenceCandidate]
    reason: str
    estimated_seconds: Optional[float]
    diagnostics: Tuple[CandidateDiagnostic, ...] = ()


def estimate_latency_seconds(
    candidate: InferenceCandidate,
    *,
    new_tokens: int = DEFAULT_NEW_TOKENS,
    output_tokens: int = DEFAULT_OUTPUT_TOKENS,
    snapshot_transfer_ms: float = 0.0,
    cold_start_ms: float = 0.0,
    max_sample_age_ms: float = DEFAULT_MAX_SAMPLE_AGE_MS,
) -> Optional[float]:
    """Estimate RTT + queue + prefill + decode in seconds using coherent units.

    Returns None when speed telemetry is missing, zero, or too old so
    missing data never creates an artificial advantage.
    """
    if (
        candidate.prefill_tps is None
        or candidate.decode_tps is None
        or candidate.prefill_tps <= 0.0
        or candidate.decode_tps <= 0.0
    ):
        return None
    if candidate.sample_age_ms is not None and candidate.sample_age_ms > max_sample_age_ms:
        return None

    rtt_s = max(0.0, float(candidate.rtt_ms or 0.0)) / 1000.0
    queue_s = max(0.0, float(candidate.estimated_wait_ms or 0.0)) / 1000.0
    extra_s = (max(0.0, snapshot_transfer_ms) + max(0.0, cold_start_ms)) / 1000.0
    prefill_s = max(0, int(new_tokens)) / float(candidate.prefill_tps)
    decode_s = max(0, int(output_tokens)) / float(candidate.decode_tps)
    return rtt_s + queue_s + extra_s + prefill_s + decode_s


def _check_eligibility(
    candidate: InferenceCandidate,
    *,
    workspace_id: Optional[str],
    required_model: Optional[str],
    required_fingerprint: Optional[str],
    required_context_tokens: int,
    required_capabilities: Iterable[str],
    reserved_slots: int,
    require_auto_allowed: bool,
) -> Tuple[bool, str]:
    if not candidate.enabled:
        return False, "disabled"
    if require_auto_allowed and not candidate.auto_allowed:
        return False, "auto_not_allowed"
    if not candidate.trusted:
        return False, "untrusted_origin"
    if not candidate.has_credential:
        return False, "missing_credential"
    if not candidate.contract_ok:
        return False, "incompatible_contract"
    if candidate.circuit_open:
        return False, "circuit_open"
    if candidate.status in {"draining", "unavailable"}:
        return False, f"status_{candidate.status}"
    if candidate.allowed_workspaces:
        if not workspace_id or workspace_id not in candidate.allowed_workspaces:
            return False, "workspace_forbidden"
    if required_model:
        if candidate.allowed_models and required_model not in candidate.allowed_models:
            return False, "model_not_allowed"
        known_models = set(candidate.available_models)
        if candidate.loaded_model:
            known_models.add(candidate.loaded_model)
        if known_models and required_model not in known_models:
            return False, "model_not_available"
    if required_fingerprint:
        if not candidate.model_fingerprint or candidate.model_fingerprint != required_fingerprint:
            return False, "fingerprint_mismatch"
    if required_context_tokens > 0 and candidate.context_window is not None:
        if candidate.context_window < required_context_tokens:
            return False, "context_window_too_small"
    missing_caps = [cap for cap in required_capabilities if cap not in candidate.capabilities]
    if missing_caps:
        return False, f"missing_capabilities:{','.join(sorted(missing_caps))}"
    if candidate.capacity is not None:
        if candidate.capacity <= 0:
            return False, "zero_capacity"
        used = max(0, int(candidate.active or 0)) + max(0, int(reserved_slots))
        if used >= candidate.capacity and (candidate.estimated_wait_ms is None):
            return False, "at_capacity"
    return True, "ok"


class InferenceSelector:
    """Deterministic host selector with injectable clock and local slot reservations."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_sample_age_ms: float = DEFAULT_MAX_SAMPLE_AGE_MS,
    ):
        self._clock = clock
        self._max_sample_age_ms = max(1000.0, float(max_sample_age_ms))
        self._lock = threading.Lock()
        self._reserved: Dict[str, int] = {}

    def reserved_for(self, origin: str) -> int:
        with self._lock:
            return self._reserved.get(origin, 0)

    def reserve(self, origin: str) -> None:
        with self._lock:
            self._reserved[origin] = self._reserved.get(origin, 0) + 1

    def release(self, origin: str) -> None:
        with self._lock:
            cur = self._reserved.get(origin, 0)
            if cur <= 1:
                self._reserved.pop(origin, None)
            else:
                self._reserved[origin] = cur - 1

    def select(
        self,
        candidates: Sequence[InferenceCandidate],
        *,
        pinned_name: Optional[str] = None,
        auto_select: bool = False,
        active_owner_name: Optional[str] = None,
        workspace_id: Optional[str] = None,
        required_model: Optional[str] = None,
        required_fingerprint: Optional[str] = None,
        required_context_tokens: int = 0,
        required_capabilities: Iterable[str] = (),
        new_tokens: int = DEFAULT_NEW_TOKENS,
        output_tokens: int = DEFAULT_OUTPUT_TOKENS,
        is_recovery: bool = False,
        snapshot_transfer_ms: float = 0.0,
        cold_start_ms: float = 0.0,
        reserve_slot: bool = False,
    ) -> SelectionOutcome:
        req_caps = tuple(required_capabilities)
        diagnostics: List[CandidateDiagnostic] = []

        # Explicit pinned selection without auto mode never silently switches hosts.
        if not auto_select:
            if not pinned_name:
                return SelectionOutcome(
                    selected=None,
                    reason="no_pinned_server",
                    estimated_seconds=None,
                    diagnostics=(),
                )
            matches = [c for c in candidates if c.name == pinned_name]
            if not matches:
                return SelectionOutcome(
                    selected=None,
                    reason=f"pinned_server_not_found:{pinned_name}",
                    estimated_seconds=None,
                    diagnostics=(),
                )
            cand = matches[0]
            reserved = self.reserved_for(cand.origin)
            ok, reason = _check_eligibility(
                cand,
                workspace_id=workspace_id,
                required_model=required_model,
                required_fingerprint=required_fingerprint,
                required_context_tokens=required_context_tokens,
                required_capabilities=req_caps,
                reserved_slots=reserved,
                require_auto_allowed=False,
            )
            est = estimate_latency_seconds(
                cand,
                new_tokens=new_tokens,
                output_tokens=output_tokens,
                max_sample_age_ms=self._max_sample_age_ms,
            )
            diag = CandidateDiagnostic(cand.name, cand.origin, ok, reason, est)
            if not ok:
                return SelectionOutcome(
                    selected=None,
                    reason=f"pinned_unavailable:{reason}",
                    estimated_seconds=est,
                    diagnostics=(diag,),
                )
            if reserve_slot:
                self.reserve(cand.origin)
            return SelectionOutcome(
                selected=cand,
                reason="pinned_selected",
                estimated_seconds=est,
                diagnostics=(diag,),
            )

        # Evaluate all candidates for auto mode
        eligible_entries: List[Tuple[InferenceCandidate, Optional[float], int]] = []
        for cand in candidates:
            reserved = self.reserved_for(cand.origin)
            ok, reason = _check_eligibility(
                cand,
                workspace_id=workspace_id,
                required_model=required_model,
                required_fingerprint=required_fingerprint,
                required_context_tokens=required_context_tokens,
                required_capabilities=req_caps,
                reserved_slots=reserved,
                require_auto_allowed=True,
            )
            recovery_extra = (
                (snapshot_transfer_ms, cold_start_ms)
                if is_recovery and active_owner_name and cand.name != active_owner_name
                else (0.0, 0.0)
            )
            est = estimate_latency_seconds(
                cand,
                new_tokens=new_tokens,
                output_tokens=output_tokens,
                snapshot_transfer_ms=recovery_extra[0],
                cold_start_ms=recovery_extra[1],
                max_sample_age_ms=self._max_sample_age_ms,
            )
            diagnostics.append(CandidateDiagnostic(cand.name, cand.origin, ok, reason, est))
            if ok:
                eligible_entries.append((cand, est, reserved))

        if not eligible_entries:
            return SelectionOutcome(
                selected=None,
                reason="no_eligible_servers",
                estimated_seconds=None,
                diagnostics=tuple(diagnostics),
            )

        # Active conversation affinity: keep healthy owner rather than bouncing across hosts.
        if active_owner_name:
            for cand, est, _res in eligible_entries:
                if cand.name == active_owner_name:
                    if reserve_slot:
                        self.reserve(cand.origin)
                    return SelectionOutcome(
                        selected=cand,
                        reason="active_conversation_affinity",
                        estimated_seconds=est,
                        diagnostics=tuple(diagnostics),
                    )

        # Compare measured estimates when every eligible host has comparable fresh telemetry,
        # otherwise compare measured hosts first (if reliable) or fall back to priority/load/name.
        def _rank_key(entry: Tuple[InferenceCandidate, Optional[float], int]) -> Tuple:
            cand, est, reserved = entry
            load = max(0, int(cand.active or 0)) + max(0, int(cand.queued or 0)) + reserved
            cap = int(cand.capacity or 0)
            if est is not None:
                return (0, round(est, 6), cand.priority, load, -cap, cand.name)
            return (1, float("inf"), cand.priority, -cap, load, cand.name)

        best_cand, best_est, _ = min(eligible_entries, key=_rank_key)
        if reserve_slot:
            self.reserve(best_cand.origin)
        return SelectionOutcome(
            selected=best_cand,
            reason="estimated_fastest" if best_est is not None else "priority_fallback",
            estimated_seconds=best_est,
            diagnostics=tuple(diagnostics),
        )
