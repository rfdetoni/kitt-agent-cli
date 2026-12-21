"""Progressive escalation manager and handoff compact builder."""

from __future__ import annotations

from typing import List, Dict, Any, Optional
from kitt.domain.routing import ExecutionHandoff

ESCALATION_STATES = {
    "SMALL_ATTEMPT",
    "RETRY_SMALL",
    "ESCALATE_LARGE",
    "SUCCESS",
    "HUMAN_APPROVAL",
    "BLOCKED"
}


class EscalationManager:
    """Manages progressive escalation state machine between small and large model execution."""

    def __init__(self, max_small_retries: int = 1):
        self.max_small_retries = max_small_retries
        self.state = "SMALL_ATTEMPT"
        self.retry_count = 0
        self.errors: List[str] = []
        self.verified_facts: List[str] = []
        self.tool_results: List[Dict[str, Any]] = []
        self.validation_results: List[Dict[str, Any]] = []
        self.tokens_in = 0
        self.tokens_out = 0

    def record_attempt(self, success: bool, error: Optional[str] = None, tokens_in: int = 0, tokens_out: int = 0) -> str:
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out

        if success:
            self.state = "SUCCESS"
            return self.state

        if error:
            self.errors.append(error)

        if self.state == "SMALL_ATTEMPT":
            if self.retry_count < self.max_small_retries:
                self.retry_count += 1
                self.state = "RETRY_SMALL"
            else:
                self.state = "ESCALATE_LARGE"
        elif self.state == "RETRY_SMALL":
            self.state = "ESCALATE_LARGE"
        elif self.state == "ESCALATE_LARGE":
            self.state = "BLOCKED"

        return self.state

    def add_fact(self, fact: str) -> None:
        if fact and fact not in self.verified_facts:
            self.verified_facts.append(fact)

    def add_tool_result(self, tool_name: str, success: bool, summary: str) -> None:
        self.tool_results.append({
            "tool": tool_name,
            "success": success,
            "summary": summary[:200]
        })

    def create_handoff(self, original_task: str, sources: List[Dict[str, Any]] | None = None) -> ExecutionHandoff:
        """Build a compact ExecutionHandoff payload containing facts and results without chain-of-thought."""
        return ExecutionHandoff(
            original_task=original_task,
            verified_facts=tuple(self.verified_facts),
            selected_sources=tuple(sources or []),
            tool_results=tuple(self.tool_results),
            errors=tuple(self.errors),
            validation_results=tuple(self.validation_results),
            pending_actions=(),
            input_tokens_spent=self.tokens_in,
            output_tokens_spent=self.tokens_out
        )


def eligible_escalation(processor, cmd, profile, request=None, *, features=None, caps=None):
    """Explicit local execution candidate; never expand egress or tool authority.

    A handoff after execution may carry repository evidence, so a different
    network origin is not eligible even when both profiles are configured.
    """
    from dataclasses import replace
    from kitt.domain.local_model import uses_local_model_budget, is_local_profile
    from kitt.core.turn_helpers import _reverse_proxy_identity
    from kitt.domain.shell_facade import shell_wire_enabled
    from kitt.router.features import TaskFeatureExtractor

    config = getattr(processor, "config", None)
    router = getattr(getattr(processor, "router", None), "config", None)
    routes = getattr(router, "routing", {})
    profiles = getattr(router, "profiles", {})
    name = routes.get("decision-escalation")
    candidate = profiles.get(name)
    principal = str(getattr(getattr(cmd, "security_context", None), "principal_type", "") or "").upper()
    if (not candidate or name == "decision" or name == routes.get("decision")
            or getattr(config, "decision_mode", "auto") == "off" or routes.get("decision") == "off"
            or getattr(processor, "execution_client", None) is not None
            or getattr(processor, "_specialist_execution", None) is not None
            or principal in {"CONTRACT_PLANNER", "CONTRACT_VALIDATOR", "GOAL"}
            or getattr(cmd, "mode", "") in {"plan", "ask"}
            or getattr(cmd, "attachments", None)
            or not uses_local_model_budget(profile) or not uses_local_model_budget(candidate)
            or _reverse_proxy_identity(candidate) is not None
            or (candidate.backend, candidate.base_url, candidate.model) ==
               (profile.backend, profile.base_url, profile.model)):
        return None

    privacy = getattr(getattr(processor, "egress_policy", None), "mode", None) or getattr(config, "privacy_mode", "hybrid_redacted")
    if (privacy in {"offline", "local_only"} or getattr(profile, "trust_local_network", False) is True) and not is_local_profile(candidate):
        return None
    if request is not None:
        # Do not hand off source/receipts to another network principal.
        if not (is_local_profile(profile) and is_local_profile(candidate)):
            if (candidate.backend, candidate.base_url, candidate.credential_ref, candidate.api_key) != (
                profile.backend, profile.base_url, profile.credential_ref, profile.api_key
            ):
                return None
        if shell_wire_enabled(profile) != shell_wire_enabled(candidate):
            return None
        if bool(candidate.supports_tools) != bool(profile.supports_tools):
            return None
    task = getattr(getattr(processor, "session_state", None), "last_task", None)
    if features is None and task is not None:
        features = TaskFeatureExtractor.from_task(task, prompt=cmd.prompt, explicit_files=tuple(cmd.explicit_files))
    elif features is None:
        features = TaskFeatureExtractor.extract(cmd.prompt, explicit_files=tuple(cmd.explicit_files))
    if caps is None:
        caps = processor._routing_capabilities()
    decision = processor.routing_policy.select_route(features, caps, privacy_mode=privacy, user_override_profile=name)
    if decision.selected_profile != name:
        return None
    if request is not None:
        budget = getattr(processor, "execution_budgets", {}).get(cmd.turn_id)
        if budget is None:
            return None
        snapshot = budget.snapshot()
        usage, limits, reserved = snapshot["usage"], snapshot["budget"], snapshot["reserved"]
        if (usage["model_calls"] + reserved["calls"] >= limits["max_model_calls"]
                or usage["duration_ms"] >= limits["max_duration_ms"]):
            return None
    return name, replace(candidate, wire_format=profile.wire_format) if request is not None else candidate
