from __future__ import annotations

from kitt.domain.entities import DEFAULT_CONTEXT_WINDOW

import os
from dataclasses import dataclass

from kitt.settings.overlay import runtime_overrides
from kitt.settings.runtime_flags import verification_full_enabled


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "enabled"}


def _env_recovery_limit(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return int(default)
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer from 0 to 8") from exc
    if not 0 <= value <= 8:
        raise ValueError(f"{name} must be an integer from 0 to 8")
    return value


def _env_clamped_int(name: str, default: int, *, low: int, high: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        value = int(default)
    else:
        try:
            value = int(raw)
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer") from exc
    return max(low, min(high, value))


@dataclass(frozen=True)
class RuntimeConfig:
    history_enabled: bool = True
    persistence_enabled: bool = True
    privacy_mode: str = "hybrid_redacted"
    autonomous_shell_network: bool = True

    artifact_inline_limit: int = 32768
    max_artifact_bytes: int = 8 * 1024 * 1024
    artifact_page_bytes: int = 32768

    max_children: int = 4
    max_child_depth: int = 1
    child_token_budget: int = 2048
    child_timeout_seconds: float = 120.0

    process_timeout_seconds: int = 120
    process_output_bytes: int = 262144
    process_grace_seconds: float = 3.0

    max_read_lines: int = 5000
    max_read_bytes: int = 262144
    max_search_results: int = 200
    max_search_bytes: int = 262144
    max_search_time_ms: int = 3000
    max_tool_calls_per_turn: int = 24
    max_model_calls_per_turn: int = 16
    max_input_tokens_per_turn: int = 262144
    max_output_tokens_per_turn: int = 131072
    max_total_tokens_per_turn: int = 327680
    max_cost_per_turn: float = 2.0
    max_turn_duration_seconds: float = 1800.0
    max_subagents_per_turn: int = 4
    agent_loop_action_budget: int = 4
    max_malformed_tool_recoveries: int = 2
    max_policy_denial_recoveries: int = 2
    max_output_limit_recoveries: int = 2
    max_completion_recoveries: int = 2
    max_python_calls_per_turn: int = 2

    compaction_keep_recent: int = 6
    max_compaction_cycles: int = 2

    tool_receipt_min_tokens: int = 160
    tool_receipt_excerpt_chars: int = 320

    max_skills_per_prompt: int = 1
    max_skill_body_chars: int = 4000
    skill_discovery_max_roots: int = 8
    skill_discovery_max_depth: int = 5
    skill_discovery_max_files: int = 256
    skill_discovery_max_file_bytes: int = 256 * 1024
    skill_discovery_max_total_bytes: int = 4 * 1024 * 1024
    max_harness_chars: int = 2000
    max_index_file_bytes: int = 512 * 1024
    max_index_files: int = 20000
    max_index_bytes: int = 256 * 1024 * 1024

    dream_enabled: bool = True
    dream_auto_enabled: bool = False
    dream_auto_commit: bool = False
    dream_min_interval_hours: int = 24
    dream_min_completed_sessions: int = 5
    dream_max_sessions: int = 20
    dream_max_entries: int = 200

    decision_mode: str = "auto"  # auto | off (compact decision model)
    semantic_mode: str = "off"  # off | auto | local (semantic step only)
    local_aux_llm: str = "auto"  # auto | on | off (auxiliary LLM calls on small local models)
    prompt_enrichment: str = "auto"  # auto | off (context model expands short prompts into advisory brief)
    prompt_enrichment_min_chars: int = 8
    prompt_enrichment_max_chars: int = 240
    context_window_default: int = DEFAULT_CONTEXT_WINDOW
    reserved_output_tokens: int = 1200
    max_tool_output_chars: int = 4000
    context_retrieval_token_ratio: float = 0.25
    max_context_retrieval_tokens: int = 8192

    # Backward-compatible setting name. This TTL applies only after the user
    # has decided and a single-use grant has been issued; PENDING approvals and
    # PendingAction records never expire automatically.
    approval_ttl_seconds: float = 300.0
    max_correction_cycles: int = 2
    max_followup_generation: int = 3
    max_followup_per_turn: int = 2
    switch_workspace_in_memory_only: bool = False

    architect_enabled: bool = True
    daemon_enabled: bool = True
    daemon_auto_start: bool = True
    daemon_local_fallback: bool = False
    # Frontend facades may read shared state/config but must not start a second
    # scheduler/extensions lifecycle when the daemon owns execution.
    frontend_only: bool = False
    retained_agents_enabled: bool = True
    executable_skills_enabled: bool = True
    scheduler_enabled: bool = True
    wake_scheduler_enabled: bool = True
    peer_agent_messages_enabled: bool = True
    provider_failover_enabled: bool = True
    provider_park_seconds: float = 30.0
    verify_full_enabled: bool = False

    @classmethod
    def from_env(cls) -> "RuntimeConfig":
        allowed = set(cls.__dataclass_fields__)
        values = runtime_overrides(allowed)
        values.update(
            architect_enabled=_env_bool("KITT_ARCHITECT", values.get("architect_enabled", True)),
            daemon_enabled=_env_bool("KITT_DAEMON", values.get("daemon_enabled", True)),
            daemon_auto_start=_env_bool("KITT_DAEMON_AUTO_START", values.get("daemon_auto_start", True)),
            daemon_local_fallback=_env_bool("KITT_DAEMON_LOCAL_FALLBACK", values.get("daemon_local_fallback", False)),
            retained_agents_enabled=_env_bool("KITT_RETAINED_AGENTS", values.get("retained_agents_enabled", True)),
            executable_skills_enabled=_env_bool("KITT_EXECUTABLE_SKILLS", values.get("executable_skills_enabled", True)),
            scheduler_enabled=_env_bool("KITT_SCHEDULER", values.get("scheduler_enabled", True)),
            wake_scheduler_enabled=_env_bool("KITT_WAKE_SCHEDULER", values.get("wake_scheduler_enabled", True)),
            peer_agent_messages_enabled=_env_bool("KITT_PEER_AGENT_MESSAGES", values.get("peer_agent_messages_enabled", True)),
            provider_failover_enabled=_env_bool("KITT_PROVIDER_FAILOVER", values.get("provider_failover_enabled", True)),
            verify_full_enabled=verification_full_enabled(bool(values.get("verify_full_enabled", False))),
        )
        recovery_vars = {
            "max_malformed_tool_recoveries": "KITT_MAX_MALFORMED_TOOL_RECOVERIES",
            "max_policy_denial_recoveries": "KITT_MAX_POLICY_DENIAL_RECOVERIES",
            "max_output_limit_recoveries": "KITT_MAX_OUTPUT_LIMIT_RECOVERIES",
            "max_completion_recoveries": "KITT_MAX_COMPLETION_RECOVERIES",
            "max_python_calls_per_turn": "KITT_MAX_PYTHON_CALLS_PER_TURN",
        }
        defaults = cls()
        for field, env in recovery_vars.items():
            values[field] = _env_recovery_limit(env, int(values.get(field, getattr(defaults, field))))
        mode = os.getenv("KITT_SEMANTIC_MODE", str(values.get("semantic_mode", "off"))).strip().lower()
        values["semantic_mode"] = mode if mode in {"off", "auto", "local"} else "off"
        decision = os.getenv("KITT_AGENT_DECISION_MODE", str(values.get("decision_mode", "auto"))).strip().lower()
        values["decision_mode"] = decision if decision in {"auto", "off"} else "off"
        aux = os.getenv("KITT_LOCAL_AUX_LLM", str(values.get("local_aux_llm", "auto"))).strip().lower()
        values["local_aux_llm"] = aux if aux in {"auto", "on", "off"} else "auto"
        enrich = os.getenv("KITT_PROMPT_ENRICHMENT", str(values.get("prompt_enrichment", "auto"))).strip().lower()
        values["prompt_enrichment"] = enrich if enrich in {"auto", "off"} else "auto"
        enrich_max = _env_clamped_int(
            "KITT_PROMPT_ENRICHMENT_MAX_CHARS",
            int(values.get("prompt_enrichment_max_chars", defaults.prompt_enrichment_max_chars)),
            low=40,
            high=2000,
        )
        enrich_min = _env_clamped_int(
            "KITT_PROMPT_ENRICHMENT_MIN_CHARS",
            int(values.get("prompt_enrichment_min_chars", defaults.prompt_enrichment_min_chars)),
            low=1,
            high=200,
        )
        if enrich_min >= enrich_max:
            enrich_min = max(1, enrich_max - 1)
        values["prompt_enrichment_min_chars"] = enrich_min
        values["prompt_enrichment_max_chars"] = enrich_max
        return cls(**values)

    @property
    def approval_grant_ttl_seconds(self) -> float:
        return self.approval_ttl_seconds

    @property
    def ephemeral(self) -> bool:
        return not (self.history_enabled and self.persistence_enabled)
