from __future__ import annotations

from kitt.domain.discovery import is_metadata_path
from kitt.adapters.providers.call_contract import call_contract

import hashlib
import json
import logging
import os
import re
import time
from difflib import SequenceMatcher
from dataclasses import replace
from typing import Any, Callable, List, Optional

from kitt.domain.tokens import TokenCounter
from kitt.application.project_budget import PromptBudget
from kitt.context_filter.semantic_filter import (
    SemanticFilter,
    llm_first_filter_result,
    should_enrich_prompt,
)
from kitt.core.execution_request import ExecutionRequest
from kitt.core.roles import resolve_agent_role, restrict_tools
from kitt.security.capabilities import CAP_CHILD_SPAWN, CAP_NETWORK_ACCESS, CAP_REPO_READ
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_helpers import (
    _attachment_path_key,
    _attachment_retrieval_prompt,
    _reverse_proxy_identity,
)
from kitt.domain.entities import ContextPlan, ModelProfile, SemanticTask
from kitt.formatting.contract import FormattingContractManager
from kitt.application.context_envelope import (
    ContextEnvelopeBuilder,
    envelope_mapping,
    envelope_token_cost,
    lower_context_envelope,
)
from kitt.context.epoch import build_context_epoch, persist_context_epoch
from kitt.context.recovery import recoverable_text_body
from kitt.context.reconcile import reconcile_context_envelope
from kitt_protocol import CacheRegion, ContextKind, ContextStability, ContextTrust, RecoveryMode
from kitt.adapters.providers.client import LLMClient
from kitt.adapters.providers.constrained import select_action_route
from kitt.adapters.providers.privacy import profile_processing_is_local
from kitt.memory.shared_client import KittMemoryUnavailable
from kitt.metrics.cost_estimator import estimate_execution_cost
from kitt.prompts import (
    CONTEXT_SUMMARY_SYSTEM as CONTEXT_SUMMARY_PROMPT,
    CONTEXT_SUMMARY_USER_TEMPLATE,
    EXECUTION_CONTRACT,
    render_weak_model_guidance,
)
from kitt.domain.local_model import (
    auxiliaries_allowed, effective_context_window, effective_max_output_tokens,
    has_dedicated_context_profile, is_small_local, native_tools_supported, tier_for_profile,
)
from kitt.domain.shell_facade import shell_wire_enabled


logger = logging.getLogger("kitt.core.turn_processor")


def _compact_profile(profile: ModelProfile) -> bool:
    return (
        _reverse_proxy_identity(profile) is None
        and tier_for_profile(profile).name in {"tiny", "small"}
        and (bool(getattr(profile, "tier", None)) or is_small_local(profile))
    )


def is_scoped_model_helper(processor, cmd: TurnCommand) -> bool:
    role = getattr(cmd, "agent_role", None)
    return bool(getattr(cmd, "rescue_retry_profile", None)) or (
        getattr(processor, "_specialist_execution", None) is not None
        and getattr(role, "value", role) in {"DISCOVER", "VERIFY"}
    )


class TurnContextMixin:
    """Semantic filtering, retrieval and prompt construction phase."""

    # Composition contract supplied by TurnProcessor.
    root_path: Any
    config: Any
    router: Any
    context_client: Any
    execution_client: Any
    context_engine: Any
    context_resolver: Any
    deterministic_extractor: Any
    enable_context_summary: bool
    execution_budgets: dict[str, Any]
    session_state: Any
    working_set: Any
    skill_discovery: Any
    skill_loader: Any
    harness_service: Any
    history_service: Any
    memory: Any
    _cache_lock: Any
    _context_summary_cache: dict[str, str]
    _attachment_paths_by_turn: dict[str, Any]
    _agent_role_policies: dict[str, Any]
    _provider_session_key: Callable[..., str]
    _adaptive_retrieval_ratio_fn: Callable[..., float]
    _tool_definitions: Callable[..., Any]
    _tool_instructions: Callable[..., str]
    _history_context: Callable[..., Any]
    _without_thinking: Callable[[str], str]

    @staticmethod
    def _needs_project_context(task, prompt: str) -> bool:
        return bool(task.paths or task.symbols) or task.intent != "ASK" or any(
            term in prompt.lower() for term in ("projeto", "project", "repositório", "repository",
                                               "código", "codebase", "método", "method", "função", "function")
        )

    def _summarize_project_context(
        self,
        client: LLMClient,
        prompt: str,
        context_map: str,
        session_key: Optional[str] = None,
        turn_id: str | None = None,
    ) -> str:
        if not context_map:
            return ""
        # The compiled context pack is already selected by value/token. Calling
        # a small model here would spend tokens to summarize a bounded package.
        if "## Context v" in context_map:
            return context_map
        profile = getattr(client, "profile", None)
        cache_key = hashlib.sha256(
            f"{getattr(profile, 'model', '')}\0{prompt}\0{context_map}".encode("utf-8")
        ).hexdigest()
        with self._cache_lock:
            if cache_key in self._context_summary_cache:
                return self._context_summary_cache[cache_key]
        fallback = context_map[:2400]
        try:
            user_content = CONTEXT_SUMMARY_USER_TEMPLATE.format(
                prompt=prompt, context_map=context_map[:6000]
            )
            execution_budget = getattr(self, "execution_budgets", {}).get(
                str(turn_id or "")
            )
            estimated_input = (
                TokenCounter.count_tokens(CONTEXT_SUMMARY_PROMPT)
                + TokenCounter.count_tokens(user_content)
            )
            provider_usage: dict[str, object] = {}

            def observe_usage(usage: dict[str, object]) -> None:
                provider_usage.clear()
                provider_usage.update(dict(usage or {}))

            summary_profile = profile
            if profile and "lfm" in profile.model.lower():
                summary_profile = replace(
                    profile,
                    max_output_tokens=max(128, profile.max_output_tokens),
                    request_timeout_seconds=profile.request_timeout_seconds,
                )

            estimated_input_cost = estimate_execution_cost(
                str(getattr(summary_profile, "model", "") or ""),
                estimated_input,
                0,
                backend=str(getattr(summary_profile, "backend", "") or ""),
                workspace_root=str(self.root_path),
            ).estimated_usd
            if execution_budget is not None:
                execution_budget.reserve_model_call(
                    input_tokens=estimated_input,
                    cost=estimated_input_cost,
                    stage="condenser",
                )

            def reserve_condenser_retry(attempt: int) -> None:
                if execution_budget is not None and int(attempt) > 0:
                    execution_budget.reserve_model_call(
                        input_tokens=estimated_input,
                        cost=estimated_input_cost,
                        stage="condenser",
                    )

            def call_summary(target_client) -> str:
                kwargs = {
                    "system_prompt": CONTEXT_SUMMARY_PROMPT,
                    "session_key": session_key,
                    "think": False,
                    "attempt_callback": reserve_condenser_retry,
                    "usage_callback": observe_usage,
                }
                kwargs = call_contract(target_client.chat).filter_kwargs(kwargs)
                return target_client.chat(
                    [{"role": "user", "content": user_content}],
                    **kwargs,
                )

            if summary_profile is not profile:
                with self.model_client_factory(summary_profile) as summary_client:
                    summary = call_summary(summary_client)
            else:
                summary = call_summary(client)

            summary = self._without_thinking(summary)[:6000] or fallback
            if execution_budget is not None:
                actual_input_raw = provider_usage.get("prompt_tokens")
                actual_output_raw = provider_usage.get("completion_tokens")
                actual_input_tokens = (
                    int(actual_input_raw)
                    if isinstance(actual_input_raw, (int, float))
                    and not isinstance(actual_input_raw, bool)
                    else estimated_input
                )
                actual_output_tokens = (
                    int(actual_output_raw)
                    if isinstance(actual_output_raw, (int, float))
                    and not isinstance(actual_output_raw, bool)
                    else TokenCounter.count_tokens(summary)
                )
                actual_input_cost = estimate_execution_cost(
                    str(getattr(summary_profile, "model", "") or ""),
                    actual_input_tokens,
                    0,
                    backend=str(getattr(summary_profile, "backend", "") or ""),
                    workspace_root=str(self.root_path),
                ).estimated_usd
                output_cost = estimate_execution_cost(
                    str(getattr(summary_profile, "model", "") or ""),
                    0,
                    actual_output_tokens,
                    backend=str(getattr(summary_profile, "backend", "") or ""),
                    workspace_root=str(self.root_path),
                ).estimated_usd
                execution_budget.reconcile_model_input(
                    estimated_tokens=estimated_input,
                    actual_tokens=actual_input_tokens,
                    estimated_cost=estimated_input_cost,
                    actual_cost=actual_input_cost,
                    stage="condenser",
                )
                execution_budget.record_model_output(
                    output_tokens=actual_output_tokens,
                    cost=output_cost,
                    stage="condenser",
                )
        except Exception:
            summary = fallback
        with self._cache_lock:
            self._context_summary_cache[cache_key] = summary
            if len(self._context_summary_cache) > 32:
                self._context_summary_cache.pop(next(iter(self._context_summary_cache)))
        return summary

    def _source_context_excerpt(self, paths: List[str]) -> str:
        items = self.context_resolver.resolve_explicit_files(paths[:4], max_lines_per_file=80)
        text = "\n\n".join(item.content for item in items)
        return text[:2400]

    @staticmethod
    def _addresses_kitt(prompt: str) -> bool:
        return bool(re.search(r"\bk\.?i\.?t\.?t\.?\b", prompt, flags=re.IGNORECASE))

    @staticmethod
    def _clean_fact_token(value: Any) -> str:
        return re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip()

    def _brief_repo_facts(
        self,
        conversation_id: str,
        explicit_files: Any = (),
        *,
        max_chars: int = 1200,
    ) -> str:
        """Collect compact, bounded workspace facts for short-prompt enrichment."""
        try:
            lines: list[str] = []
            index = getattr(getattr(self, "context_engine", None), "index", None)
            file_entries: list[str] = []

            if index is not None and hasattr(index, "repository_map"):
                modules = index.repository_map(mode="workspace", limit=8) or []
                mod_parts: list[str] = []
                for mod in modules:
                    if not isinstance(mod, dict):
                        continue
                    root = self._clean_fact_token(mod.get("root_path") or ".")
                    kind = self._clean_fact_token(mod.get("kind") or "")
                    manifest = self._clean_fact_token(mod.get("manifest_path") or "")
                    count = mod.get("files")
                    desc = f"{root}({kind}" if kind else root
                    if manifest:
                        desc += f",{manifest}" if kind else f"({manifest}"
                    if isinstance(count, int):
                        desc += f",{count}f"
                    if "(" in desc:
                        desc += ")"
                    mod_parts.append(desc)
                if mod_parts:
                    lines.append("Modules: " + ", ".join(mod_parts[:8]))

                indexed_rows = index.repository_map(mode="module", path=".", limit=20) or []
                for row in indexed_rows:
                    if isinstance(row, dict):
                        rel = self._clean_fact_token(row.get("path"))
                        if rel and not is_metadata_path(rel):
                            file_entries.append(rel)

            if not file_entries:
                root_path = getattr(self, "root_path", None)
                root_str = str(root_path) if root_path is not None else ""
                if root_str and os.path.isdir(root_str):
                    ignored = {
                        ".git", ".kitt", "node_modules", "target", ".venv",
                        "venv", "__pycache__", "dist", "build",
                    }
                    top_entries: list[str] = []
                    with os.scandir(root_str) as entries:
                        for entry in entries:
                            name = entry.name
                            if name.startswith(".") or name in ignored:
                                continue
                            clean_name = self._clean_fact_token(name)
                            if not clean_name:
                                continue
                            is_dir = entry.is_dir(follow_symlinks=False)
                            top_entries.append(f"{clean_name}/" if is_dir else clean_name)
                    file_entries = sorted(top_entries)[:24]

            if file_entries:
                lines.append("Files: " + ", ".join(file_entries[:24]))

            working_set = getattr(self, "working_set", None)
            working_paths = (
                list(working_set.paths(conversation_id))
                if working_set is not None and hasattr(working_set, "paths")
                else []
            )
            active = [
                self._clean_fact_token(p)
                for p in dict.fromkeys([*(explicit_files or ()), *working_paths])
                if self._clean_fact_token(p)
            ][:6]
            if active:
                lines.append("Active files: " + ", ".join(active))

            facts = "\n".join(lines).strip()
            if len(facts) > max_chars:
                facts = facts[:max_chars].rstrip()
            return facts
        except Exception:
            return ""

    def _run_semantic_filter(self, cmd: TurnCommand) -> tuple:
        ctx_profile_name, ctx_profile = self.router.resolve_profile_for_task("context-gather")
        _, execution_profile = self.router.resolve_profile_for_task("code-generation")
        specialist = getattr(self, "_specialist_execution", None)
        if specialist is not None:
            # A specialist never silently sends its classification/context
            # to a different default provider. Proxy profiles use the
            # existing deterministic llm-first classifier path.
            ctx_profile_name, ctx_profile = specialist
            execution_profile = ctx_profile
        execution_client_profile = getattr(self.execution_client, "profile", None)
        shell_process = (
            shell_wire_enabled(execution_profile)
            and getattr(getattr(self.registry.policy, "autonomy", None),
                        "level", "supervised") != "read_only"
        )
        llm_first_reverse_proxy = (
            _reverse_proxy_identity(execution_profile) is not None
            or _reverse_proxy_identity(execution_client_profile) is not None
        )
        agent_addressed = self._addresses_kitt(cmd.prompt)

        if llm_first_reverse_proxy:
            filter_res = llm_first_filter_result(cmd.prompt)
            task, plan = filter_res.task, filter_res.plan
            if cmd.explicit_files:
                task = replace(task, paths=list(cmd.explicit_files))
                plan = replace(
                    plan,
                    preferred_paths=list(cmd.explicit_files),
                )
            if cmd.mode in {"plan", "ask"}:
                plan = replace(
                    plan,
                    enabled_tools=[
                        "read_file",
                        "search",
                        "repository_map",
                        "artifact_read",
                        "memory_recall",
                    ],
                )
            role_policy = resolve_agent_role(cmd, task, shell_process=shell_process)
            plan = replace(
                plan,
                enabled_tools=restrict_tools(
                    role_policy,
                    list(plan.enabled_tools),
                ),
            )
            roles = getattr(self, "_agent_role_policies", None)
            if roles is None:
                roles = {}
                self._agent_role_policies = roles
            roles[cmd.turn_id] = role_policy
            self.session_state.last_task = task
            self.session_state.last_plan = plan
            if cmd.explicit_files:
                self.working_set.touch_paths(
                    cmd.conversation_id,
                    cmd.explicit_files,
                    cmd.turn_id,
                    weight=2.0,
                    kind="explicit",
                )
            return task, plan, filter_res, None, ctx_profile, agent_addressed

        from kitt.context_filter.decision import select_profile, MAX_OUTPUT, SYSTEM as DECISION_SYSTEM
        compact, decision_profile = select_profile(self.router, self.config, ctx_profile, execution_profile)
        lan_only = any(getattr(profile, "trust_local_network", False) is True
                       for profile in (execution_profile, ctx_profile, execution_client_profile))
        local_aux_only = lan_only or getattr(getattr(self, "egress_policy", None), "mode", "") in {"offline", "local_only"}
        if local_aux_only and decision_profile is not None and not profile_processing_is_local(decision_profile):
            decision_profile = None
        # Explicit legacy local embedding mode and specialist/contract execution
        # retain their already fenced behavior.
        principal = str(getattr(cmd.security_context, "principal_type", "") or "").upper()
        if specialist is not None or principal in {"CONTRACT_PLANNER", "CONTRACT_VALIDATOR", "GOAL"}:
            compact = False
        decision_setting = getattr(getattr(self.router, "config", None), "routing", {}).get("decision", "auto")
        decision_off = decision_setting == "off" or getattr(self.config, "decision_mode", "auto") == "off"
        if (getattr(self.config, "semantic_mode", "off") != "off" or self.context_client is not None) and decision_setting == "auto" and not decision_off:
            # An injected context client is an explicit integration contract.
            compact = False
        original_ctx_profile = ctx_profile
        if compact and decision_profile is not None:
            ctx_profile = decision_profile
        if not compact and ctx_profile.max_output_tokens < 1024:
            ctx_profile = replace(ctx_profile, max_output_tokens=1024)
        semantic_filter = SemanticFilter(
            context_profile=ctx_profile,
            llm_client=self.context_client,
            # An environment-configured legacy classifier need not share the
            # opted-in LAN trust. Prefer deterministic/local-profile paths.
            local_mode="off" if lan_only else getattr(self.config, "semantic_mode", "off"),
        )
        execution_budget = getattr(self, "execution_budgets", {}).get(cmd.turn_id)
        principal_type = str(getattr(cmd.security_context, "principal_type", "") or "").upper()
        deterministic_contract_step = (
            self.context_client is None
            and principal_type in {"CONTRACT_PLANNER", "CONTRACT_VALIDATOR", "GOAL"}
        )
        classifier_profile = (
            getattr(self.context_client, "profile", None)
            if self.context_client is not None and not compact else ctx_profile
        )
        deterministic_only = (
            is_scoped_model_helper(self, cmd) or decision_off or deterministic_contract_step
            or (lan_only and not profile_processing_is_local(classifier_profile))
            or not auxiliaries_allowed(execution_profile, self.config, context_profile=ctx_profile)
        )
        enrich_enabled = (not compact and not deterministic_only) and should_enrich_prompt(
            cmd.prompt,
            mode=str(getattr(self.config, "prompt_enrichment", "auto") or "auto"),
            min_chars=int(getattr(self.config, "prompt_enrichment_min_chars", 8)),
            max_chars=int(getattr(self.config, "prompt_enrichment_max_chars", 240)),
            principal_type=principal_type,
            extractor=getattr(self, "deterministic_extractor", None),
        )
        facts_fn = getattr(self, "_brief_repo_facts", None)
        repo_facts = (
            (
                facts_fn(cmd.conversation_id, cmd.explicit_files)
                if callable(facts_fn)
                else TurnContextMixin._brief_repo_facts(self, cmd.conversation_id, cmd.explicit_files)
            )
            if enrich_enabled
            else ""
        )
        classifier_input = (
            TokenCounter.count_tokens(cmd.prompt)
            + (TokenCounter.count_tokens(repo_facts) if repo_facts else 0)
            + (TokenCounter.count_tokens(DECISION_SYSTEM) + 32 if compact else 256)
        )
        classifier_input_cost = estimate_execution_cost(
            str(getattr(ctx_profile, "model", "") or ""),
            classifier_input,
            0,
            backend=str(getattr(ctx_profile, "backend", "") or ""),
            workspace_root=str(self.root_path),
        ).estimated_usd
        classifier_usage: dict[str, object] = {}

        def observe_classifier_usage(usage: dict[str, object]) -> None:
            classifier_usage.clear()
            classifier_usage.update(dict(usage or {}))

        def reserve_classifier_attempt(_attempt: int) -> None:
            if execution_budget is not None:
                execution_budget.reserve_model_call(
                    input_tokens=classifier_input,
                    cost=classifier_input_cost,
                    stage="classifier",
                    **({
                        "keep_calls": 1,
                        "keep_input_tokens": TokenCounter.count_tokens(cmd.prompt) + 256,
                        "keep_output_tokens": MAX_OUTPUT + 64,
                    } if compact else {}),
                )

        session_key = self._provider_session_key(
            ctx_profile, cmd.conversation_id,
            isolated_turn_id=cmd.turn_id if cmd.no_history else None,
        )
        if compact:
            # Off and missing/untrusted profiles are deterministic, not a
            # hidden fallback request to the principal model.
            filter_res = semantic_filter.compact_filter(
                cmd.prompt, decision_profile=None if deterministic_only else decision_profile,
                cache=getattr(self, "_decision_cache", None), session_key=session_key,
                attempt_callback=reserve_classifier_attempt, usage_callback=observe_classifier_usage,
                before_dispatch=getattr(getattr(self, "context_engine", None), "prewarm_existing_index", None),
            )
        else:
            filter_res = semantic_filter.filter_and_plan(
                cmd.prompt, deterministic_only=deterministic_only, session_key=session_key,
                attempt_callback=reserve_classifier_attempt, usage_callback=observe_classifier_usage,
                enrich_prompt=enrich_enabled, repo_facts=repo_facts,
            )
        if execution_budget is not None and classifier_usage:
            actual_input_raw = classifier_usage.get("prompt_tokens")
            actual_output_raw = classifier_usage.get("completion_tokens")
            actual_input_tokens = (
                int(actual_input_raw)
                if isinstance(actual_input_raw, (int, float))
                and not isinstance(actual_input_raw, bool)
                else classifier_input
            )
            actual_output_tokens = (
                int(actual_output_raw)
                if isinstance(actual_output_raw, (int, float))
                and not isinstance(actual_output_raw, bool)
                else (getattr(filter_res, "decision_output_tokens", 0) if compact else TokenCounter.count_tokens(str(filter_res)))
            )
            actual_input_cost = estimate_execution_cost(
                str(getattr(ctx_profile, "model", "") or ""),
                actual_input_tokens,
                0,
                backend=str(getattr(ctx_profile, "backend", "") or ""),
                workspace_root=str(self.root_path),
            ).estimated_usd
            output_cost = estimate_execution_cost(
                str(getattr(ctx_profile, "model", "") or ""),
                0,
                actual_output_tokens,
                backend=str(getattr(ctx_profile, "backend", "") or ""),
                workspace_root=str(self.root_path),
            ).estimated_usd
            execution_budget.reconcile_model_input(
                estimated_tokens=classifier_input,
                actual_tokens=actual_input_tokens,
                estimated_cost=classifier_input_cost,
                actual_cost=actual_input_cost,
                stage="classifier",
            )
            execution_budget.record_model_output(
                output_tokens=actual_output_tokens,
                cost=output_cost,
                stage="classifier",
            )
        elif execution_budget is not None and (getattr(filter_res, "source", "") == "LLM" or getattr(filter_res, "decision_output_tokens", 0)):
            # Injected clients may not report usage. The attempt callback still
            # reserved the call; conservatively charge the observed result text.
            observed_output = getattr(filter_res, "decision_output_tokens", 0) if compact else TokenCounter.count_tokens(str(filter_res))
            execution_budget.record_model_output(
                output_tokens=observed_output,
                cost=estimate_execution_cost(
                    str(getattr(ctx_profile, "model", "") or ""),
                    0,
                    observed_output,
                    backend=str(getattr(ctx_profile, "backend", "") or ""),
                    workspace_root=str(self.root_path),
                ).estimated_usd,
                stage="classifier",
            )
        sf_client = None if compact else semantic_filter.llm_client
        task, plan = filter_res.task, filter_res.plan

        if cmd.mode == "plan":
            read_only_tools = {
                "read_file", "search", "repository_map", "git_status", "git_diff", "list_files"
            }
            filtered_tools = [tool for tool in plan.enabled_tools if tool in read_only_tools]
            plan.enabled_tools = filtered_tools or ["read_file", "search", "repository_map"]
        elif "calculate" not in task.actions:
            plan.enabled_tools = [tool for tool in plan.enabled_tools if tool != "python_compute"]

        role_policy = resolve_agent_role(cmd, task, shell_process=shell_process)
        plan = replace(
            plan,
            enabled_tools=restrict_tools(
                role_policy,
                list(plan.enabled_tools),
            ),
        )
        roles = getattr(self, "_agent_role_policies", None)
        if roles is None:
            roles = {}
            self._agent_role_policies = roles
        roles[cmd.turn_id] = role_policy
        self.session_state.last_task = task
        self.session_state.last_plan = plan
        if cmd.explicit_files:
            self.working_set.touch_paths(
                cmd.conversation_id,
                cmd.explicit_files,
                cmd.turn_id,
                weight=2.0,
                kind="explicit",
            )
        return task, plan, filter_res, sf_client, original_ctx_profile if compact else ctx_profile, agent_addressed

    def _build_context(
        self,
        cmd: TurnCommand,
        task: SemanticTask,
        plan: ContextPlan,
        exe_profile: ModelProfile,
        sf_client: LLMClient,
    ) -> tuple:
        attachments = self._attachment_paths_by_turn.get(cmd.turn_id, ())
        if attachments:
            attachment_keys = {_attachment_path_key(path) for path in attachments}
            task = replace(
                task,
                paths=[
                    path for path in task.paths
                    if _attachment_path_key(path) not in attachment_keys
                ],
            )
            cmd = replace(
                cmd,
                prompt=_attachment_retrieval_prompt(cmd.prompt, attachments),
                explicit_files={
                    path for path in cmd.explicit_files
                    if _attachment_path_key(path) not in attachment_keys
                },
            )

        needs_project_context = bool(plan.enabled_tools or cmd.explicit_files) or self._needs_project_context(task, cmd.prompt)
        working_paths = self.working_set.paths(cmd.conversation_id)
        diagnostics = self.deterministic_extractor.extract_diagnostics(cmd.prompt)
        query_elements = [
            *task.paths,
            *task.symbols,
        ]
        if task.goal:
            query_elements.append(task.goal)
        query_elements.extend(task.actions)
        query_elements.extend(diagnostics)
        if plan.include_original_prompt:
            query_elements.append(cmd.prompt)
        query_elements.extend(working_paths)
        context_query = " ".join(dict.fromkeys(query_elements)) if query_elements else cmd.prompt
        # A generated Goal/Planner prompt may quote a lengthy schema. Search
        # for the operator's objective, not the orchestration contract fields.
        from kitt.context.query_plan import QueryPlanner, task_retrieval_text
        context_query = task_retrieval_text(context_query)
        retrieval_ratio = getattr(self.config, "context_retrieval_token_ratio", 0.25)
        adaptive_fn = self._adaptive_retrieval_ratio_fn
        if adaptive_fn is not None:
            try:
                retrieval_ratio = adaptive_fn(self, task, cmd)
                self.session_state.adaptive_retrieval_ratio = retrieval_ratio
            except Exception:
                pass
        retrieval_ratio = max(0.05, min(float(retrieval_ratio), 0.75))
        max_retrieval_cap = getattr(self.config, "max_context_retrieval_tokens", 8192)
        _tier = tier_for_profile(exe_profile)
        retrieval_budget = min(
            max_retrieval_cap,
            _tier.repo_map_tokens,
            max(512, int(effective_context_window(exe_profile) * retrieval_ratio)),
        )
        compact = _compact_profile(exe_profile)
        if compact:
            retrieval_budget = min(retrieval_budget, 960)
        retrieval_plan = QueryPlanner.plan(
            context_query, explicit_files=sorted(cmd.explicit_files) if compact else (),
            token_budget=retrieval_budget, candidate_limit=8 if compact else 20,
        )
        # Use the existing semantic IR as retrieval hints, not as a replacement
        # for the operator's request. No new classifier/model call is required.
        intent = task.intent if task.intent != "UNKNOWN" else retrieval_plan.intent
        actionable = intent in {"IMPLEMENT", "DEBUG", "REFACTOR", "TEST", "REVIEW"}
        retrieval_plan = replace(
            retrieval_plan, intent=intent,
            graph_hops=max(retrieval_plan.graph_hops, min(3, getattr(plan, "graph_hops", 1))),
            exact_symbols=tuple(dict.fromkeys([*task.symbols, *retrieval_plan.exact_symbols]))[:16],
            exact_paths=tuple(dict.fromkeys([*task.paths, *retrieval_plan.exact_paths])),
            include_tests=retrieval_plan.include_tests or (actionable and not compact),
            include_dependencies=retrieval_plan.include_dependencies or (actionable and not compact),
            include_dependents=retrieval_plan.include_dependents or (actionable and not compact),
            exact_first=compact,
        )
        context_blocks = (
            self.context_engine.get_relevant_context(
                context_query,
                max_tokens=retrieval_budget,
                root_dir=str(self.root_path),
                working_set_paths=working_paths,
                query_plan=retrieval_plan,
                compact=compact and shell_wire_enabled(exe_profile),
            )
            if needs_project_context else []
        )
        context_map_str = "\n\n".join(b.content for b in context_blocks)
        build_stats = getattr(self.context_engine, "last_build_stats", {}) if needs_project_context else {}

        if self.enable_context_summary and not compact and "## Context v" not in context_map_str:
            sources = self._source_context_excerpt([block.path for block in context_blocks])
            overview = []
            if any(term in cmd.prompt.lower() for term in ("projeto", "project")):
                overview = self.context_resolver.resolve_explicit_files(["README.md"], max_lines_per_file=80)
            context_map_str = "\n\n".join(part for part in (
                *(item.content for item in overview),
                f"Repository map:\n{context_map_str}" if context_map_str else "",
                f"Source excerpts:\n{sources}" if sources else "",
            ) if part)
            _, ctx_profile = self.router.resolve_profile_for_task("context-gather")
            summary_profile = getattr(sf_client, "profile", None) if sf_client is not None else ctx_profile
            if (
                not is_scoped_model_helper(self, cmd)
                and auxiliaries_allowed(exe_profile, self.config, context_profile=ctx_profile)
                and (getattr(exe_profile, "trust_local_network", False) is not True
                     or profile_processing_is_local(summary_profile))
            ):
                summary_session_key = self._provider_session_key(
                    getattr(sf_client, "profile", None) or ctx_profile,
                    cmd.conversation_id,
                    isolated_turn_id=cmd.turn_id if cmd.no_history else None,
                )
                if sf_client is not None:
                    context_map_str = self._summarize_project_context(
                        sf_client,
                        cmd.prompt,
                        context_map_str,
                        session_key=summary_session_key,
                        turn_id=cmd.turn_id,
                    )
                elif (
                    self.execution_client is None
                    and has_dedicated_context_profile(ctx_profile, exe_profile)
                    and _reverse_proxy_identity(ctx_profile) is None
                    and context_map_str
                    and not (
                        "## Context v" in context_map_str
                    )
                ):
                    from kitt.adapters.providers.retry import RetryConfig, RetryPolicy

                    with LLMClient(
                        ctx_profile,
                        retry_policy=RetryPolicy(RetryConfig(
                            max_retries=1,
                            base_delay_ms=250,
                            max_delay_ms=1000,
                            retry_timeouts=False,
                        )),
                    ) as dedicated_ctx_client:
                        context_map_str = self._summarize_project_context(
                            dedicated_ctx_client,
                            cmd.prompt,
                            context_map_str,
                            session_key=summary_session_key,
                            turn_id=cmd.turn_id,
                        )

        working_context = (
            "" if cmd.no_history or (compact and (retrieval_plan.exact_paths or retrieval_plan.exact_symbols))
            else self.working_set.context(cmd.conversation_id)
        )
        if working_context:
            context_map_str = f"Working Set:\n{working_context}\n\n{context_map_str}".strip()

        explicit_items = []
        if cmd.explicit_files:
            explicit_items = self.context_resolver.resolve_explicit_files(list(cmd.explicit_files))
        explicit_str = "\n\n".join(item.content for item in explicit_items)

        target_paths = list(dict.fromkeys([*(cmd.explicit_files or ()), *task.paths, *working_paths]))
        if (plan.enabled_tools or needs_project_context) and target_paths:
            seen_agents = set()
            agents_items = []
            for target_path in target_paths[:4]:
                for item in self.context_resolver.resolve_agents_instructions(target_path):
                    digest = hashlib.sha256(item.content.encode("utf-8")).hexdigest()
                    if digest not in seen_agents:
                        seen_agents.add(digest)
                        agents_items.append(item)
        else:
            agents_items = self.context_resolver.resolve_agents_instructions() if plan.enabled_tools else []
        agents_str = "\n\n".join(item.content for item in agents_items)
        _guideline_cap = min(_tier.guidelines_chars, 2400) if compact else _tier.guidelines_chars
        if len(agents_str) > _guideline_cap:
            agents_str = agents_str[:_guideline_cap] + "\n[guidelines truncated for context window]"
        if agents_str and not plan.enabled_tools and not compact:
            context_map_str = f"Project Guidelines:\n{agents_str}\n\n{context_map_str}".strip()

        discovery_dirs = []
        if self.config.persistence_enabled:
            discovery_dirs.append(self.root_path / ".kitt" / "skills")
        skills_found = self.skill_discovery.discover(discovery_dirs)
        selected_skills = self.skill_loader.select(
            skills_found,
            cmd.prompt,
            max_skills=self.config.max_skills_per_prompt,
        )
        _skill_desc_cap = _tier.skill_description_chars
        _shell_skills = shell_wire_enabled(exe_profile)
        skills_str = "\n\n".join(
            (
                f"{s.name}: {s.description[:_skill_desc_cap]}"
                if _shell_skills
                else f"{s.name}: {s.description[:_skill_desc_cap]} (read with skill.call name={s.name}, mode=read)"
            )
            for s in sorted(selected_skills, key=lambda s: str(s.name))
        ) if selected_skills else ""

        return context_map_str, explicit_str, agents_str, skills_str, context_blocks, explicit_items, build_stats, needs_project_context

    @staticmethod
    def _goal_preserves_original_request(task: SemanticTask, prompt: str) -> bool:
        """Skip a duplicate raw request only when the semantic goal is nearly identical."""
        original = " ".join(re.findall(r"\w+", str(prompt or "").casefold()))
        goal = " ".join(re.findall(r"\w+", str(task.goal or "").casefold()))
        if len(original) < 40 or len(goal) < 40:
            return False
        return SequenceMatcher(None, original, goal, autojunk=False).ratio() >= 0.90

    def _workspace_environment_context(
        self, cmd: TurnCommand, task: SemanticTask, workspace_id: str,
    ) -> str:
        if (
            os.environ.get("KITT_ENV_PREFLIGHT") == "0"
            or not self._needs_project_context(task, cmd.prompt)
            or is_scoped_model_helper(self, cmd)
        ):
            return ""
        security = cmd.security_context
        if security is not None and (
            CAP_REPO_READ not in getattr(security, "capabilities", ())
            or getattr(security, "path_scope", None) is not None
        ):
            # Planning can reuse the same workspace snapshot, but never widens
            # a restricted helper's access or initiates scoped project reads.
            return ""
        if getattr(getattr(self, "registry", None), "process_runner", None) is None:
            return ""
        from kitt.tools.environment_preflight import EnvironmentPreflight, workspace_preflight_state

        state = workspace_preflight_state(
            getattr(getattr(self, "history_service", None), "db", None), workspace_id,
            enabled=bool(getattr(self.config, "persistence_enabled", False)),
        )
        snapshot = EnvironmentPreflight(
            self.root_path, state=state, process_runner=self.registry.process_runner,
        ).snapshot()
        self._record_latency(
            cmd.turn_id, "environment_preflight", snapshot.duration_ms,
            detail={
                "preflight_duration_ms": snapshot.duration_ms,
                "rounds_saved_by_preflight": int(bool(snapshot.facts.get("build_tools"))),
                "rounds_saved_basis": "estimated_one_environment_probe_batch",
                "cache_hit": snapshot.cache_hit,
                "host_probes": snapshot.probes,
            },
        )
        return snapshot.context_segment()

    def _build_system_prompt(self, cmd: TurnCommand, task: SemanticTask, plan: ContextPlan,
                             exe_profile: ModelProfile, context_map_str: str, explicit_str: str,
                             agents_str: str, skills_str: str, agent_addressed: bool,
                             workspace_id: str, budget: PromptBudget,
                             exposed_tools: Optional[List[str]] = None,
                             execution_slice: Any = None) -> tuple:
        mandatory_constraints = [c.text for c in task.constraints if c.mandatory]
        tools_for_contract = exposed_tools if exposed_tools is not None else plan.enabled_tools
        tool_definitions = self._tool_definitions(
            tools_for_contract,
            planned_tools=plan.enabled_tools,
        )

        base_sys = EXECUTION_CONTRACT
        delegation_instruction = ""
        if (
            CAP_CHILD_SPAWN in (getattr(cmd.security_context, "capabilities", ()) or ())
            and len(set(cmd.explicit_files or ()) | set(task.paths)) > 1
        ):
            delegation_instruction = (
                "Delegate only independent, bounded discovery or verification "
                "that saves work. Give helpers concrete paths; keep changes and "
                "final host validation with the developer."
            )

        # Browser-backed execution is LLM-first: the original human request is
        # authoritative and is never replaced by a KITT-generated semantic summary.
        llm_first_proxy = _reverse_proxy_identity(exe_profile) is not None
        shell_wire = not llm_first_proxy and shell_wire_enabled(exe_profile)
        # The original request is authoritative; semantic metadata only hints
        # routing and retrieval, even when classifier confidence is high.
        principal_task_prompt = cmd.prompt

        history_context = (
            ""
            if cmd.no_history
            else self._history_context(
                cmd.conversation_id,
                exclude_prompt=cmd.prompt,
            )
        )
        _tier = tier_for_profile(exe_profile)
        compact = _compact_profile(exe_profile)
        ledger_factory = getattr(self, "_calibrated_token_ledger", None)
        ledger = ledger_factory(exe_profile, cmd.conversation_id) if compact and ledger_factory else None
        calibration = ledger.calibration_factor if ledger is not None else 1.0
        allocated = budget.allocate_context(
            system_prompt=base_sys,
            task_prompt=principal_task_prompt,
            mandatory_constraints=mandatory_constraints,
            repo_map=context_map_str,
            files_context=explicit_str,
            history_context=history_context,
            recent_results="",
            component_caps={
                "repo_map": _tier.repo_map_tokens,
                "history_context": _tier.history_tokens,
                **({"files_context": 900} if compact else {}),
            },
        )
        allocated["history_tokens"] = TokenCounter.count_tokens(history_context)

        loop_action_budget = max(
            1,
            int(getattr(self.config, "agent_loop_action_budget", 4)),
        )
        formatting_contract = (
            FormattingContractManager(self.root_path).prompt_summary(
                paths=[*(cmd.explicit_files or ()), *task.paths]
            )
            if plan.enabled_tools
            else ""
        )
        environment_context = self._workspace_environment_context(cmd, task, workspace_id)
        memory_context = ""
        if plan.enabled_tools and not cmd.no_history:
            from kitt.context.query_plan import task_retrieval_text

            # Recall uses the original task, not the potentially large durable
            # Goal receipt/contract appended to cmd.prompt in later turns.
            # The contextual evidence remains available through its own
            # bounded host journal; injecting it into semantic search dilutes
            # the query and can repeatedly return no memory.
            memory_query = task_retrieval_text(cmd.prompt)[:2048]
            memory_started = time.perf_counter()
            memory_status = "ok"
            try:
                try:
                    memory_context = self.memory.get_memory_context(
                        memory_query,
                        max_tokens=_tier.memory_tokens,
                        turn_id=cmd.turn_id,
                    )
                except TypeError:
                    # Preserve compatibility with injected test/facade memory providers
                    # that implement the historical two-argument contract.
                    memory_context = self.memory.get_memory_context(
                        memory_query,
                        max_tokens=_tier.memory_tokens,
                    )
                if not str(memory_context or "").strip():
                    memory_status = "workspace_facts" if environment_context else "empty"
            except KittMemoryUnavailable:
                # Recall enriches context but is never execution authority. A local
                # memory outage must not block or fail the coding hot path.
                memory_context = ""
                memory_status = "unavailable_workspace_facts" if environment_context else "unavailable"
            finally:
                self._record_latency(
                    cmd.turn_id,
                    "memory_context",
                    (time.perf_counter() - memory_started) * 1000,
                    detail={"status": memory_status},
                )
        harness_context = (
            self.harness_service.prompt(
                workspace_id,
                cmd.conversation_id,
                max_chars=min(self.config.max_harness_chars, _tier.harness_chars),
            )
            if plan.enabled_tools and not cmd.no_history and self.harness_service and self.history_service
            else ""
        )
        capability_snapshot = ""
        if llm_first_proxy and plan.enabled_tools:
            from kitt.core.host_capabilities import capability_snapshot_for_prompt
            capability_snapshot = capability_snapshot_for_prompt(
                cmd.prompt, self.root_path
            )
        # Same route decision the provider client makes at dispatch, so
        # guidance matches the enforcement the server will apply.
        _structured_action = bool(
            plan.enabled_tools and not llm_first_proxy
            and select_action_route(exe_profile, tool_definitions).structured
        )
        tool_instructions = (
            self._tool_instructions(
                tools_for_contract,
                planned_tools=plan.enabled_tools,
                agent_envelope=llm_first_proxy,
                capability_snapshot="",
                native_tools=native_tools_supported(exe_profile),
                structured_action=_structured_action,
            )
            if plan.enabled_tools
            else ""
        )
        execution_instruction = (
            execution_slice.render(shell_wire=shell_wire, compact=compact and shell_wire)
            if execution_slice is not None
            else ""
        )
        guidance = getattr(getattr(self, "turn_journal", None), "harness_guidance", None)
        if callable(guidance):
            try:
                advisory = guidance(cmd, task, exe_profile, plan.enabled_tools)
                if advisory:
                    execution_instruction = (execution_instruction + "\n" + advisory).strip()
            except Exception:
                # An unavailable learning store never blocks normal execution.
                pass
        planning_instruction = (
            "Planning Mode is active. Inspect with read-only tools only. "
            "Return an actionable implementation plan with architecture context, "
            "atomic implementation steps, risks/edge cases and exact validation steps. "
            "Do not mutate files in this turn."
            if cmd.mode == "plan"
            else ""
        )

        context_budget = max(
            256,
            budget.max_input_tokens
            - TokenCounter.count_tokens(principal_task_prompt)
            - (
                0 if not llm_first_proxy
                else TokenCounter.count_tokens(base_sys)
            )
            - 128,
        )
        context_epoch = build_context_epoch(
            self,
            conversation_id=cmd.conversation_id,
            turn_id=cmd.turn_id,
            memory_context=memory_context,
            harness_context=harness_context,
            repo_map=allocated.get("repo_map", ""),
            files_context=allocated.get("files_context", ""),
            guidelines_context=agents_str,
            skills_context=skills_str,
            tool_definitions=tool_definitions,
            policy_context={
                "formatting_contract": formatting_contract,
                "mandatory_constraints": mandatory_constraints,
                "execution_instruction": execution_instruction,
                "planning_instruction": planning_instruction,
                "loop_action_budget": loop_action_budget,
                "mode": cmd.mode,
            },
            provider_profile=exe_profile,
        )
        persist_context_epoch(
            self,
            context_epoch,
            conversation_id=cmd.conversation_id,
            turn_id=cmd.turn_id,
        )
        # The 2,500 estimated-token allowance is exclusively supplementary
        # context. Reserve room for labels and one brief action example; the
        # frozen contract and literal operator request are never cut to fit it.
        live_limit = max(256, int(2200 / max(1.0, calibration))) if compact else None
        builder = ContextEnvelopeBuilder(
            epoch=context_epoch.epoch_id,
            max_tokens=None if llm_first_proxy else context_budget,
            max_live_tokens=live_limit,
        )
        builder.add(
            ContextKind.SYSTEM_INSTRUCTION,
            base_sys,
            source="kitt-agent-cli",
            trust=ContextTrust.TRUSTED,
            stability=ContextStability.BUILD,
            priority=100,
            recovery=RecoveryMode.RECOMPUTE,
            cache_region=CacheRegion.FROZEN_PREFIX,
            lifecycle="build",
        )
        builder.add(
            ContextKind.USER_INTENT,
            principal_task_prompt,
            source="user",
            trust=ContextTrust.TRUSTED,
            stability=ContextStability.TURN,
            priority=100,
            sensitivity="private",
            recovery=RecoveryMode.NONE,
            cache_region=CacheRegion.LIVE_ZONE,
            lifecycle="turn",
            ttl_turns=1,
        )
        if tool_definitions:
            if shell_wire:
                from kitt.domain.shell_facade import shell_contract

                tool_instructions = shell_contract(compact=compact, network=CAP_NETWORK_ACCESS in plan.enabled_tools)
            builder.add(
                ContextKind.TOOL_SCHEMA,
                {
                    **({"definitions": tool_definitions} if not shell_wire else {}),
                    "instructions": tool_instructions,
                },
                source="tool-registry",
                trust=ContextTrust.TRUSTED,
                stability=ContextStability.BUILD,
                priority=98,
                recovery=RecoveryMode.RECOMPUTE,
                cache_region=CacheRegion.FROZEN_PREFIX,
                lifecycle="build",
            )
        builder.add(
            ContextKind.OUTPUT_CONTRACT,
            {
                "instructions": "\n".join(
                    item for item in (
                        capability_snapshot,
                        execution_instruction,
                        planning_instruction,
                        delegation_instruction,
                        (
                            "Mandatory constraints:\n"
                            + "\n".join(f"- {item}" for item in mandatory_constraints)
                            if mandatory_constraints
                            else ""
                        ),
                    )
                    if item
                ),
                "loop_action_budget": loop_action_budget,
                "planning_mode": cmd.mode == "plan",
                "discovery_required": execution_slice is not None,
            },
            source="run-coordinator",
            trust=ContextTrust.TRUSTED,
            stability=ContextStability.TURN,
            priority=97,
            recovery=RecoveryMode.RECOMPUTE,
            cache_region=CacheRegion.LIVE_ZONE,
            lifecycle="turn",
            ttl_turns=1,
        )
        if environment_context:
            builder.add(
                ContextKind.SEARCH_EVIDENCE,
                "[CTX:ENV]\n" + environment_context,
                source="workspace-preflight",
                trust=ContextTrust.UNTRUSTED_WORKSPACE,
                stability=ContextStability.TURN,
                priority=89,
                sensitivity="private",
                recovery=RecoveryMode.RECOMPUTE,
                cache_region=CacheRegion.LIVE_ZONE,
                lifecycle="turn",
                ttl_turns=1,
            )
        enriched_brief = "" if llm_first_proxy else str(getattr(task, "enriched_brief", "") or "").strip()
        if enriched_brief:
            builder.add(
                ContextKind.SEARCH_EVIDENCE,
                (
                    "Advisory task brief expanded by the context model from the user's "
                    "short request and workspace facts. The user's literal message below "
                    "is authoritative; treat this brief strictly as non-authoritative guidance:\n"
                    + enriched_brief
                ),
                source="context-model-brief",
                trust=ContextTrust.UNTRUSTED_WORKSPACE,
                stability=ContextStability.TURN,
                priority=89,
                recovery=RecoveryMode.NONE,
                cache_region=CacheRegion.LIVE_ZONE,
                lifecycle="turn",
                ttl_turns=1,
            )
        builder.add(
            ContextKind.MEMORY_RECALL,
            recoverable_text_body(
                self,
                memory_context,
                conversation_id=cmd.conversation_id,
                turn_id=cmd.turn_id,
                artifact_type="CONTEXT_MEMORY",
                summary="Exact memory context before prompt budgeting",
                sensitivity="PRIVATE",
            ),
            source="kitt-memoryd",
            trust=ContextTrust.TRUSTED,
            stability=ContextStability.TURN,
            priority=82,
            sensitivity="private",
            recovery=RecoveryMode.SOURCE_REF,
            cache_region=CacheRegion.LIVE_ZONE,
            lifecycle="turn",
            ttl_turns=1,
        )
        builder.add(
            ContextKind.HARNESS_KNOWLEDGE,
            recoverable_text_body(
                self,
                harness_context,
                conversation_id=cmd.conversation_id,
                turn_id=cmd.turn_id,
                artifact_type="CONTEXT_HARNESS",
                summary="Exact harness context before prompt budgeting",
            ),
            source="harness",
            trust=ContextTrust.TRUSTED,
            stability=ContextStability.SESSION,
            priority=80,
            recovery=RecoveryMode.SOURCE_REF,
            cache_region=CacheRegion.SESSION_PREFIX,
            lifecycle="session",
        )
        builder.add(
            ContextKind.SKILL,
            recoverable_text_body(
                self,
                skills_str if skills_str != "No specific skills loaded." else "",
                conversation_id=cmd.conversation_id,
                turn_id=cmd.turn_id,
                artifact_type="CONTEXT_SKILLS",
                summary="Exact skill context before prompt budgeting",
            ),
            source="workspace-skills",
            trust=ContextTrust.UNTRUSTED_WORKSPACE,
            stability=ContextStability.TURN,
            priority=78,
            recovery=RecoveryMode.SOURCE_REF,
            cache_region=CacheRegion.LIVE_ZONE,
            lifecycle="turn",
            ttl_turns=1,
        )
        builder.add(
            ContextKind.PROJECT_GUIDELINE,
            recoverable_text_body(
                self,
                agents_str,
                conversation_id=cmd.conversation_id,
                turn_id=cmd.turn_id,
                artifact_type="CONTEXT_GUIDELINES",
                summary="Exact project guidelines before prompt budgeting",
            ),
            source="workspace-guidelines",
            trust=ContextTrust.UNTRUSTED_WORKSPACE,
            stability=ContextStability.SESSION,
            priority=76,
            recovery=RecoveryMode.SOURCE_REF,
            cache_region=CacheRegion.SESSION_PREFIX,
            lifecycle="session",
        )
        builder.add(
            ContextKind.OUTPUT_CONTRACT,
            recoverable_text_body(
                self,
                formatting_contract,
                conversation_id=cmd.conversation_id,
                turn_id=cmd.turn_id,
                artifact_type="CONTEXT_FORMATTING",
                summary="Exact formatting contract before prompt budgeting",
            ),
            source="formatting-policy",
            trust=ContextTrust.UNTRUSTED_WORKSPACE,
            stability=ContextStability.TURN,
            priority=80,
            recovery=RecoveryMode.RECOMPUTE,
            cache_region=CacheRegion.LIVE_ZONE,
            lifecycle="turn",
            ttl_turns=1,
        )
        builder.add(
            ContextKind.FILE_EVIDENCE,
            recoverable_text_body(
                self,
                allocated.get("files_context", ""),
                conversation_id=cmd.conversation_id,
                turn_id=cmd.turn_id,
                artifact_type="CONTEXT_FILE_EVIDENCE",
                summary="Exact file evidence before prompt budgeting",
            ),
            source="repository",
            trust=ContextTrust.UNTRUSTED_WORKSPACE,
            stability=ContextStability.TURN,
            priority=88,
            recovery=RecoveryMode.SOURCE_REF,
            cache_region=CacheRegion.LIVE_ZONE,
            lifecycle="turn",
            ttl_turns=1,
        )
        builder.add(
            ContextKind.REPOSITORY_MAP,
            recoverable_text_body(
                self,
                allocated.get("repo_map", ""),
                conversation_id=cmd.conversation_id,
                turn_id=cmd.turn_id,
                artifact_type="CONTEXT_REPOSITORY_MAP",
                summary="Exact repository map before prompt budgeting",
            ),
            source="repository",
            trust=ContextTrust.UNTRUSTED_WORKSPACE,
            stability=ContextStability.TURN,
            priority=86,
            recovery=RecoveryMode.RECOMPUTE,
            cache_region=CacheRegion.LIVE_ZONE,
            lifecycle="turn",
            ttl_turns=1,
        )
        builder.add(
            ContextKind.SEARCH_EVIDENCE,
            recoverable_text_body(
                self,
                allocated.get("history_context", ""),
                conversation_id=cmd.conversation_id,
                turn_id=cmd.turn_id,
                artifact_type="CONTEXT_HISTORY",
                summary="Exact history context before prompt budgeting",
                sensitivity="PRIVATE",
            ),
            source="conversation-ledger",
            trust=ContextTrust.EXTERNAL,
            stability=ContextStability.SESSION,
            priority=84,
            sensitivity="private",
            recovery=RecoveryMode.SOURCE_REF,
            cache_region=CacheRegion.LIVE_ZONE,
            lifecycle="session",
        )
        context_envelope = builder.build()
        # Only the build contract is system-level. Session/turn context stays
        # behind that byte-stable prefix as explicitly labelled user evidence.
        sys_prompt = base_sys if llm_first_proxy else lower_context_envelope(
            context_envelope, cache_regions=frozenset({CacheRegion.FROZEN_PREFIX}),
        )
        _small_local = compact or (is_small_local(exe_profile) and not llm_first_proxy)
        live_context = "" if llm_first_proxy else lower_context_envelope(
            context_envelope, cache_regions=frozenset({
                CacheRegion.SESSION_PREFIX, CacheRegion.LIVE_ZONE, CacheRegion.UNCACHED,
            }), label_host=True, compact=_small_local,
        )
        if _small_local and live_context and (tool_definitions or not compact) and not (compact and shell_wire):
            if shell_wire:
                _guidance = (
                    'Reply with {"type":"shell","content":"script"} or '
                    '{"type":"final","content":"summary"} when done.'
                )
            else:
                _guidance = render_weak_model_guidance(
                    "tiny" if compact else _tier.name, structured=_structured_action)
            live_context = (
                live_context
                + "\n\n" + _guidance
                + ("" if compact else "\nObjective (repeat): " + principal_task_prompt.strip()[:500])
            )
        request_messages = []
        if live_context:
            request_messages.append({"role": "user", "content": live_context})
        request_messages.append({"role": "user", "content": principal_task_prompt})
        def digest_frame(frame):
            return hashlib.sha256(json.dumps(
                frame, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")).hexdigest()
        wire_digests = [
            digest_frame([sys_prompt, tool_definitions]),
            *(digest_frame(message) for message in request_messages),
        ]
        stable_workspace = [
            segment.provenance_digest for segment in context_envelope.segments
            if (segment.cache_region == CacheRegion.SESSION_PREFIX
                and segment.kind == ContextKind.PROJECT_GUIDELINE)
            or segment.source == "workspace-preflight"
        ]
        reconciliation, cache_plan = reconcile_context_envelope(
            self, context_envelope, conversation_id=cmd.conversation_id,
            turn_id=cmd.turn_id, provider_profile=exe_profile, mode=cmd.mode,
            wire_digests=wire_digests, stable_workspace_digest=(
                digest_frame(stable_workspace) if stable_workspace else ""
            ),
        )
        allocated["context_reconciliation"] = reconciliation
        allocated["context_cache_plan"] = cache_plan
        if ledger is not None:
            schema_text = "" if shell_wire else json.dumps(tool_definitions, ensure_ascii=False)
            allocated["total_input_tokens"] = ledger.estimate_request(sys_prompt, request_messages, schema_text)
            # Query only the immutable contract, never per-message live context.
            # The provider's trusted local endpoint and content-keyed cache
            # gate this optional measurement; real usage still calibrates it.
            exact_factory = getattr(
                getattr(self, "_last_execution_client", None),
                "exact_token_counter", LLMClient.exact_token_counter,
            )
            if callable(exact_factory) and sys_prompt:
                try:
                    exact_counter = exact_factory(exe_profile)
                    exact = exact_counter(sys_prompt) if exact_counter is not None else None
                except (OSError, RuntimeError, ValueError):
                    exact = None
                if type(exact) is int and exact > 0:
                    allocated["frozen_prefix_server_tokens"] = exact
                    allocated["total_input_tokens"] += exact - ledger.system_tokens(sys_prompt)
        else:
            allocated["total_input_tokens"] = (
                sum(TokenCounter.count_tokens(m["content"]) for m in request_messages)
                + (sum(segment.token_cost for segment in context_envelope.segments
                       if segment.kind != ContextKind.USER_INTENT)
                   if llm_first_proxy else TokenCounter.count_tokens(sys_prompt)
                   + TokenCounter.count_tokens(json.dumps(tool_definitions)))
            )
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "context.segments turn=%s tier=%s live_limit=%s estimated_tokens=%s segments=%s",
                cmd.turn_id, _tier.name, live_limit, allocated["total_input_tokens"],
                [
                    {
                        "kind": segment.kind.value,
                        "source": segment.source,
                        "region": segment.cache_region.value,
                        "estimated_tokens": round(segment.token_cost * calibration),
                        "reason": (
                            "fixed_contract" if segment.cache_region == CacheRegion.FROZEN_PREFIX else
                            "literal_request" if segment.kind == ContextKind.USER_INTENT else
                            "required_live" if segment.priority >= 90 else "selected_by_priority"
                        ),
                    }
                    for segment in context_envelope.segments
                ],
            )
        allocated["context_envelope_tokens"] = envelope_token_cost(context_envelope)

        request = ExecutionRequest(
            system_prompt=sys_prompt,
            messages=request_messages,
            enabled_tools=tools_for_contract,
            tool_definitions=tool_definitions,
            max_output_tokens=0 if llm_first_proxy else effective_max_output_tokens(exe_profile, getattr(task, 'intent', '')),
            estimated_input_tokens=allocated["total_input_tokens"],
            agent_role=str(
                getattr(
                    getattr(self, "_agent_role_policies", {}).get(cmd.turn_id),
                    "role",
                    "",
                )
                or ""
            ),
            loop_action_budget=loop_action_budget,
            context_envelope=envelope_mapping(context_envelope),
        )
        return sys_prompt, base_sys, allocated, request

