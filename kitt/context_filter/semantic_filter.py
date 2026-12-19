from kitt.adapters.providers.call_contract import call_contract
import os
import time
from typing import Any, Optional, Literal
from dataclasses import dataclass
from kitt.domain.entities import SemanticTask, ContextPlan, ModelProfile
from kitt.adapters.providers.client import LLMClient, LLMError
from kitt.context_filter.deterministic_extractor import DeterministicExtractor
from kitt.domain.context_schema import ContextFilterSchemaValidator
from kitt.context_filter.fallback import DeterministicFallbackPlanner
from kitt.context_filter.context_planner import ContextPlanner
from kitt.context_filter.local_intent import explicit_task, get_local_classifier

SYSTEM_CONTEXT_FILTER_PROMPT = """You are a Semantic Task Compiler.
Convert the user's request into a minimal, execution-oriented canonical semantic representation.

Emit ONLY a valid JSON object matching this schema:
{
  "intent": "IMPLEMENT|ASK|PLAN|DEBUG|TEST|REVIEW|DOCUMENT|REFACTOR|UNKNOWN",
  "goal": "Concise summary in the user's language (<= 300 chars)",
  "secondary_intents": [],
  "actions": ["atomic action in the user's language"],
  "symbols": ["ExactSymbolName"],
  "paths": ["exact/path/to/file.ext"],
  "technologies": ["python"],
  "constraints": [
    {
      "text": "exact substring from prompt",
      "kind": "NEGATIVE|MANDATORY|LIMIT|SCOPE",
      "source_start": 0,
      "source_end": 10,
      "mandatory": true
    }
  ],
  "validation_hints": ["run test command or check"],
  "risk": "LOW|MEDIUM|HIGH",
  "confidence": 1.0
}

RULES:
1. DO NOT solve the task or write implementation code.
2. DO NOT invent files, symbols, requirements, or dependencies not in the prompt.
3. Keep natural language fields ('goal', 'actions', 'validation_hints') concise and imperative in the user's own language; never translate them, and preserve negations and qualifiers exactly.
4. Preserve VERBATIM: file paths, identifiers, symbols, class/method names, commands, diagnostics, quoted literals, and constraint 'text'.
5. Every constraint 'text' MUST be an exact literal substring of the prompt.
6. Output JSON ONLY. No markdown, no conversation.
"""

SEMANTIC_TASK_SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": ["IMPLEMENT", "ASK", "PLAN", "DEBUG", "TEST", "REVIEW", "DOCUMENT", "REFACTOR", "UNKNOWN"]},
        "goal": {"type": "string"},
        "secondary_intents": {"type": "array", "items": {"type": "string"}},
        "actions": {"type": "array", "items": {"type": "string"}},
        "symbols": {"type": "array", "items": {"type": "string"}},
        "paths": {"type": "array", "items": {"type": "string"}},
        "technologies": {"type": "array", "items": {"type": "string"}},
        "constraints": {"type": "array", "items": {"type": "object"}},
        "validation_hints": {"type": "array", "items": {"type": "string"}},
        "risk": {"type": "string", "enum": ["LOW", "MEDIUM", "HIGH"]},
        "confidence": {"type": "number"},
        "enriched_brief": {"type": "string"},
    },
    "required": ["intent", "goal", "actions", "risk", "confidence"],
}

ENRICHMENT_PROMPT_ADDENDUM = """7. When the user's request is short or underspecified, also emit "enriched_brief" (<= 600 chars, in the user's language): clarify actionable scope, relevant existing workspace paths/modules strictly from <workspace_facts>, and concrete verification criteria.
8. NEVER invent files, symbols, or requirements absent from the prompt or <workspace_facts>, and NEVER replace or contradict user constraints. If the prompt is already concrete, purely conversational, or needs no expansion, set "enriched_brief": ""."""

_NON_ACTIONABLE_SHORT_PROMPTS = frozenset({
    "ok", "sim", "nao", "não", "isso", "yes", "no", "blz", "beleza", "certo",
    "obrigado", "obrigada", "valeu", "thanks", "thank you",
    "bom dia", "boa tarde", "boa noite", "tudo bem",
    "continuar", "continue", "pode continuar", "pode fazer",
})


def should_enrich_prompt(
    prompt: str,
    *,
    mode: str = "auto",
    min_chars: int = 8,
    max_chars: int = 240,
    principal_type: str = "",
    extractor: Optional[DeterministicExtractor] = None,
) -> bool:
    """Return whether a short prompt qualifies for advisory expansion by the context model."""
    if mode != "auto":
        return False
    if str(principal_type or "").strip().upper() in {"CONTRACT_PLANNER", "CONTRACT_VALIDATOR", "GOAL"}:
        return False
    clean = str(prompt or "").strip()
    if len(clean) < min_chars or len(clean) >= max_chars:
        return False
    if clean.startswith("/") or "[KITT" in clean:
        return False
    normalized = clean.rstrip(".,!?").strip().casefold()
    if normalized in _NON_ACTIONABLE_SHORT_PROMPTS:
        return False
    ext = extractor or DeterministicExtractor()
    if ext.is_trivial_prompt(clean) or ext.is_linguistic_task(clean):
        return False
    return True

FilterSource = Literal['LLM', 'LLM_FIRST', 'DETERMINISTIC_BYPASS', 'FALLBACK', 'LOCAL', 'ABSTAIN', 'DECISION', 'DECISION_CACHE', 'DECISION_FALLBACK']

LLM_FIRST_CAPABILITY_TOOLS = (
    "kitt_runtime",
    "run_command",
    "artifact_store",
    "artifact_read",
    "child_spawn",
    "child_ask",
    "child_inspect",
    "goal_update",
    "goal_inspect",
    "memory_recall",
    "memory_save",
    "mcp_call",
)


def _is_reverse_proxy_profile(profile: ModelProfile) -> bool:
    """Return whether semantic planning would consume a browser-backed API turn."""
    backend = str(getattr(profile, "backend", "") or "").strip().lower()
    protocol = str(getattr(profile, "protocol", "") or "").strip().lower()
    return backend in {"kitt-reverse-proxy", "kitt-proxy"} or protocol == "kitt-reverse-proxy"


@dataclass
class SemanticFilterResult:
    task: SemanticTask
    plan: ContextPlan
    source: FilterSource
    fallback_reason: Optional[str] = None
    latency_ms: float = 0.0
    decision_output_tokens: int = 0


def llm_first_filter_result(prompt: str, *, latency_ms: float = 0.0) -> SemanticFilterResult:
    """Build a non-semantic execution envelope for browser-backed agents.

    The prompt is carried verbatim. No intent, scope, language, technology or
    domain inference is performed by KITT; WebChat owns those decisions.
    """
    task = SemanticTask(
        original_prompt=prompt,
        intent="UNKNOWN",
        goal="",
        actions=[],
        paths=[],
        confidence=1.0,
    )
    plan = ContextPlan(
        search_queries=[prompt],
        preferred_paths=[],
        enabled_tools=list(LLM_FIRST_CAPABILITY_TOOLS),
        include_original_prompt=True,
        confidence=1.0,
    )
    return SemanticFilterResult(
        task=task,
        plan=plan,
        source="LLM_FIRST",
        fallback_reason="reverse_proxy_llm_first",
        latency_ms=latency_ms,
    )


class SemanticFilter:
    """Orchestrates dual-model context filtering: deterministic bypass, context LLM call, schema validation, and fallback."""

    def __init__(self, context_profile: ModelProfile, llm_client: Optional[LLMClient] = None, *, local_mode: str = "off"):
        self.profile = context_profile
        self.llm_client = llm_client
        self.extractor = DeterministicExtractor()
        self.fallback_planner = DeterministicFallbackPlanner()
        self.planner = ContextPlanner()
        self.local_mode = local_mode if local_mode in {"off", "auto", "local"} else "off"

    def compact_filter(self, prompt, *, decision_profile=None, cache=None, session_key=None,
                       attempt_callback=None, usage_callback=None, before_dispatch=None) -> SemanticFilterResult:
        """Deterministic preparation plus at most one short local classification."""
        from kitt.context_filter.decision import (
            DecisionCache, MAX_OUTPUT, MAX_PROMPT, SCHEMA, SYSTEM,
            apply_decision, parse_decision, learned_scope, SCOPES,
        )
        from kitt.adapters.providers.retry import RetryConfig, RetryPolicy
        from kitt.domain.tokens import TokenCounter

        started = time.monotonic()
        explicit = explicit_task(prompt)
        task = explicit or self.fallback_planner.generate_task(prompt)
        plan = self.planner.build_plan(task) if explicit else self.fallback_planner.generate_plan(task)
        if task.intent in {"DEBUG", "REFACTOR"}:
            plan.graph_hops = 2
        scope = learned_scope(prompt)
        if scope is not None:
            plan.graph_hops = max(plan.graph_hops, SCOPES.index(scope) + 1)

        def result(source, reason=None, tokens=0):
            return SemanticFilterResult(task, plan, source, reason,
                                        (time.monotonic() - started) * 1000, tokens)

        if (explicit is not None or self.extractor.is_trivial_prompt(prompt)
                or self.extractor.is_linguistic_task(prompt) or not decision_profile
                or len(prompt) > MAX_PROMPT or not prompt.strip()
                or prompt.strip().casefold() in _NON_ACTIONABLE_SHORT_PROMPTS):
            return result("DETERMINISTIC_BYPASS")

        key = DecisionCache.key(decision_profile, session_key or "", prompt)
        cached = cache.get(key) if cache is not None and session_key else None
        if cached is not None:
            task, plan = apply_decision(task, plan, cached)
            return result("DECISION_CACHE")

        sent = False
        try:
            # Dedicated short-lived transport: no retries, tools or generative
            # session reuse. The provider's existing endpoint/credential policy
            # remains in charge of all egress.
            inference = decision_profile.backend == "kitt-inference" or decision_profile.protocol == "kitt-inference"
            cache_kwargs = (
                {"registry": cache.inference_registry(), "close_provider_sessions": False}
                if inference and cache is not None else {}
            )
            with LLMClient(decision_profile, retry_policy=RetryPolicy(
                RetryConfig(max_retries=0, retry_timeouts=False)), **cache_kwargs) as client:
                def reserve(attempt):
                    nonlocal sent
                    if sent or attempt != 0:
                        raise RuntimeError("decision attempt limit")
                    if attempt_callback:
                        attempt_callback(attempt)
                    sent = True
                    if before_dispatch is not None:
                        try:
                            before_dispatch()
                        except (OSError, RuntimeError, ValueError):
                            pass

                kwargs = dict(system_prompt=SYSTEM, think=False, loop_action_budget=0,
                              session_key=("decision:" + DecisionCache.key(decision_profile, session_key, "")[:40]) if session_key else None,
                              attempt_callback=reserve, usage_callback=usage_callback)
                if decision_profile.supports_json:
                    kwargs.update(response_format="json", response_schema=SCHEMA)
                contract = call_contract(client.chat)
                if not contract.accepts_keyword("attempt_callback"):
                    reserve(0)
                raw = client.chat([{"role": "user", "content": prompt}], **contract.filter_kwargs(kwargs))
            decision = parse_decision(raw)
            if cache is not None and session_key and decision.intent != "UNKNOWN":
                cache.put(key, decision)
            task, plan = apply_decision(task, plan, decision)
            return result("DECISION", tokens=TokenCounter.count_tokens(raw))
        except Exception as error:
            return result("DECISION_FALLBACK", type(error).__name__, MAX_OUTPUT if sent else 0)

    def filter_and_plan(
        self,
        prompt: str,
        session_key: Optional[str] = None,
        *,
        deterministic_only: bool = False,
        attempt_callback=None,
        usage_callback=None,
        enrich_prompt: bool = False,
        repo_facts: str = "",
    ) -> SemanticFilterResult:
        start_t = time.time()

        reverse_proxy = _is_reverse_proxy_profile(self.profile)
        if reverse_proxy:
            # Browser-backed execution is LLM-first. Do not compile, classify,
            # translate, summarize, or otherwise reinterpret the human request.
            self.llm_client = None
            return llm_first_filter_result(
                prompt,
                latency_ms=(time.time() - start_t) * 1000.0,
            )

        if deterministic_only or self.extractor.is_trivial_prompt(prompt):
            task = self.fallback_planner.generate_task(prompt)
            plan = self.fallback_planner.generate_plan(task)
            latency = (time.time() - start_t) * 1000.0
            return SemanticFilterResult(
                task=task,
                plan=plan,
                source='DETERMINISTIC_BYPASS',
                fallback_reason=None,
                latency_ms=latency
            )

        if self.local_mode != "off":
            # No Ollama requirement for clear imperative rules. This also avoids
            # host initialization and network calls on the fast path.
            deterministic = explicit_task(prompt)
            if deterministic is not None:
                plan = self.planner.build_plan(deterministic)
                return SemanticFilterResult(
                    task=deterministic, plan=plan, source="DETERMINISTIC_BYPASS",
                    latency_ms=(time.time() - start_t) * 1000,
                )
            model = os.getenv("KITT_SEMANTIC_LOCAL_MODEL", "").strip()
            endpoint = os.getenv("KITT_SEMANTIC_LOCAL_URL", "http://127.0.0.1:11434")
            reason = "model_not_configured"
            if model:
                try:
                    local_task, reason = get_local_classifier(model, endpoint).classify(prompt)
                    if local_task is not None:
                        plan = self.planner.build_plan(local_task)
                        return SemanticFilterResult(
                            task=local_task, plan=plan,
                            source=("DETERMINISTIC_BYPASS"
                                    if reason == "explicit_imperative" else "LOCAL"),
                            latency_ms=(time.time() - start_t) * 1000,
                        )
                except (OSError, ValueError, RuntimeError) as exc:
                    reason = "local_provider_invalid:" + type(exc).__name__
            if self.local_mode == "local":
                task = self.fallback_planner.generate_task(prompt)
                plan = self.fallback_planner.generate_plan(task)
                return SemanticFilterResult(
                    task=task, plan=plan, source="ABSTAIN",
                    fallback_reason=reason, latency_ms=(time.time() - start_t) * 1000,
                )

        # Rule 2: Call Context LLM lazily.
        try:
            if self.llm_client is None:
                # Auxiliary classification has a deterministic fallback; it
                # must never burn minutes in provider retry backoff (the
                # cloud default is 10 retries with delays up to 60 s) before
                # degrading. One short retry covers a startup race.
                from kitt.adapters.providers.retry import RetryConfig, RetryPolicy

                self.llm_client = LLMClient(
                    self.profile,
                    retry_policy=RetryPolicy(RetryConfig(
                        max_retries=1,
                        base_delay_ms=250,
                        max_delay_ms=1000,
                        retry_timeouts=False,
                    )),
                )
            system_prompt = SYSTEM_CONTEXT_FILTER_PROMPT
            user_content = prompt
            if enrich_prompt:
                system_prompt = f"{SYSTEM_CONTEXT_FILTER_PROMPT}\n{ENRICHMENT_PROMPT_ADDENDUM}"
                clean_facts = str(repo_facts or "").strip()[:1200]
                if clean_facts:
                    user_content = (
                        f"<user_prompt>\n{prompt}\n</user_prompt>\n"
                        f"<workspace_facts>\n{clean_facts}\n</workspace_facts>"
                    )
            messages = [{"role": "user", "content": user_content}]
            kwargs: dict[str, Any] = {
                "system_prompt": system_prompt,
                "session_key": session_key,
                "think": False,
            }
            if self.profile.supports_json:
                kwargs["response_format"] = "json"
                kwargs["response_schema"] = SEMANTIC_TASK_SCHEMA
            if attempt_callback is not None:
                kwargs["attempt_callback"] = attempt_callback
            if usage_callback is not None:
                kwargs["usage_callback"] = usage_callback

            contract = call_contract(self.llm_client.chat)
            attempt_forwarded = attempt_callback is None or contract.accepts_keyword("attempt_callback")
            kwargs = contract.filter_kwargs(kwargs)

            if attempt_callback is not None and not attempt_forwarded:
                # Injected clients without retry hooks still represent exactly one
                # real call. Reserve attempt zero immediately before invoking it.
                attempt_callback(0)
            response_text = self.llm_client.chat(messages, **kwargs)

            if len(response_text) > 16384:
                raise ValueError("JSON response exceeded 16 KiB limit.")

            valid, task, err = ContextFilterSchemaValidator.validate_and_parse_task(response_text, prompt)
            latency = (time.time() - start_t) * 1000.0

            if valid:
                from kitt.context_filter.fidelity import validate_semantic_fidelity
                faithful, reason = validate_semantic_fidelity(prompt, task)
                if not faithful:
                    fallback_task = self.fallback_planner.generate_task(prompt)
                    return SemanticFilterResult(
                        task=fallback_task,
                        plan=self.fallback_planner.generate_plan(fallback_task),
                        source="FALLBACK", fallback_reason="fidelity_rejected:" + reason,
                        latency_ms=latency,
                    )
                if not enrich_prompt:
                    task.enriched_brief = ""
                plan = self.planner.build_plan(task)
                return SemanticFilterResult(
                    task=task,
                    plan=plan,
                    source='LLM',
                    fallback_reason=None,
                    latency_ms=latency
                )
            else:
                task = self.fallback_planner.generate_task(prompt)
                plan = self.fallback_planner.generate_plan(task)
                return SemanticFilterResult(
                    task=task,
                    plan=plan,
                    source='FALLBACK',
                    fallback_reason=err,
                    latency_ms=latency
                )

        except LLMError as le:
            latency = (time.time() - start_t) * 1000.0
            task = self.fallback_planner.generate_task(prompt)
            plan = self.fallback_planner.generate_plan(task)
            return SemanticFilterResult(
                task=task,
                plan=plan,
                source='FALLBACK',
                fallback_reason=f"LLM Error: {le}",
                latency_ms=latency
            )
        except Exception as e:
            latency = (time.time() - start_t) * 1000.0
            task = self.fallback_planner.generate_task(prompt)
            plan = self.fallback_planner.generate_plan(task)
            return SemanticFilterResult(
                task=task,
                plan=plan,
                source='FALLBACK',
                fallback_reason=f"Unexpected Error: {e}",
                latency_ms=latency
            )
