"""RustingStrata adapter (OpenAI-compat wire + native discovery).

RustingStrata is a pure-Rust GGUF inference server. Its wire surface
overlaps llama.cpp's (``GET /props``, ``POST /tokenize``, GBNF
``grammar``, ``response_format`` JSON Schema, ``usage`` cached-token
details + ``timings``), so discovery/tokenize reuse ``local_server``
instead of duplicating the protocol. The differences that matter are
handled here and nowhere else:

- Prompt caching is automatic by prefix/history (conversations are
  parked in host RAM / persisted with ``--prompt-cache``). There is no
  per-request ``cache_prompt``/``id_slot`` field: sending llama.cpp's
  slot fields would be wrong, so the cache-lease hook sends nothing
  and pinning is "keep the history byte-stable".
- Thinking is controlled per request: ``reasoning_effort="none"``
  disables it on every model (priority over
  ``chat_template_kwargs.enable_thinking``), and
  ``chat_template_kwargs.preserve_thinking`` keeps earlier ``<think>``
  blocks in the rendered prefix so the KV cache survives turns whose
  template would otherwise drop them.
- JSON Schema enforcement is a documented subset (no pattern, length,
  count or numeric bounds): schemas are subset-sanitized before the
  wire; host validation of the decoded envelope stays authoritative.
- ``tool_choice="required"`` does not force a call, so restricted
  decoding (schema, grammar on 400) is the guaranteed action route
  when native tools are not discovered/configured.
- The ``model`` field switches the loaded model when it names another
  known model; discovery therefore treats ``/props`` n_ctx as the
  *loaded* model's window and only enriches that descriptor.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import replace
from typing import Optional

from kitt.adapters.providers.backends.local_server import (
    descriptor_from_props,
    probe_llamacpp,
    server_root,
)
from kitt.adapters.providers.backends.openai_chat import (
    _DISCOVERED_MODELS_CACHE,
    _DISCOVERED_MODELS_LOCK,
    OpenAIChatAdapter,
    openai_models_url,
)
from kitt.adapters.providers.http_security import secure_urlopen
from kitt.domain.providers import (
    LLMRequest,
    ModelDescriptor,
    ModelDiscoveryResult,
    ProviderDiscoveryStatus,
    ProviderHealth,
)

DEFAULT_RUSTINGSTRATA_URL = "http://127.0.0.1:8080/v1"

# Model families whose chat template reasons by default; only used when
# /v1/models does not report reasoning support itself.
_THINKING_FAMILIES = ("qwen3", "qwen4", "deepseek", "glm", "gemma-4", "gemma4")


def strata_hybrid_model(model: str) -> bool:
    return any(family in model.lower() for family in _THINKING_FAMILIES)


def _enrich_strata_descriptor(
    descriptor: ModelDescriptor, *, loaded: bool, props,
) -> ModelDescriptor:
    """Strata capabilities on a /v1/models descriptor.

    Grammar/JSON-schema/tokenize/cached-token reporting are server
    properties (documented wire surface), so they hold for every listed
    model; the /props context window is the loaded model's allocation
    and is applied only to it. Tool calling stays as discovered/config:
    it depends on the model template, which neither endpoint certifies.
    """
    thinking = bool(
        descriptor.supports_thinking
        or descriptor.supports_reasoning
        or strata_hybrid_model(descriptor.id)
    )
    return replace(
        descriptor,
        provider_id="rustingstrata",
        context_window=(
            (props.context_window if props is not None else None)
            or descriptor.context_window
        ) if loaded else descriptor.context_window,
        supports_json=True,
        supports_grammar=True,
        supports_thinking=thinking,
        quantization=(
            (props.quantization if props is not None else None)
            or descriptor.quantization
        ) if loaded else descriptor.quantization,
        capabilities=tuple(sorted(set(descriptor.capabilities) | {
            "completion", "grammar", "json", "json_schema",
            "tokenize", "cached_tokens",
        } | ({"thinking"} if thinking else set()))),
        raw_metadata={
            **dict(descriptor.raw_metadata or {}),
            "loaded": loaded,
            "total_slots": props.total_slots if props is not None else None,
        },
    )


class RustingStrataAdapter(OpenAIChatAdapter):
    """Adapter for a RustingStrata server (``rustingstrata serve``)."""

    # Documented request fields; greedy when temperature is omitted, so
    # the profile temperature (0.0 default) is sent explicitly as today.
    shell_schema_fallback_to_grammar = True
    sampling_keys = (
        "top_p", "top_k", "min_p", "repeat_penalty", "seed", "stop",
    )

    def _prepare_payload(self, request: LLMRequest, payload: dict) -> None:
        # Schema subset: strip keywords the server does not enforce
        # instead of risking a 400 on stricter builds.
        response_format = payload.get("response_format")
        if isinstance(response_format, dict) and response_format.get(
                "type") == "json_schema":
            from kitt.adapters.providers.constrained import json_schema_subset

            json_schema = dict(response_format.get("json_schema") or {})
            if isinstance(json_schema.get("schema"), dict):
                json_schema["schema"] = json_schema_subset(json_schema["schema"])
                payload["response_format"] = {
                    **response_format, "json_schema": json_schema}
        # Thinking control. reasoning_effort="none" is the documented
        # kill switch with priority over enable_thinking; send both so
        # the intent survives either parsing path. Preserve-thinking
        # keeps earlier <think> blocks in the rendered prefix (the
        # client reinserts them from its in-memory cache; nothing is
        # persisted) so prompt caching survives the turn boundary.
        kwargs = dict(payload.get("chat_template_kwargs") or {})
        if request.think is False:
            payload["reasoning_effort"] = "none"
            kwargs["enable_thinking"] = False
        elif request.reasoning_effort is not None:
            from kitt.domain.local_model import reasoning_budget_for_effort

            level, _ = reasoning_budget_for_effort(request.reasoning_effort)
            if request.think is True and level == "none":
                level = "low"
            payload["reasoning_effort"] = level
            if level == "none":
                kwargs["enable_thinking"] = False
            elif request.think is True:
                kwargs["enable_thinking"] = True
        elif request.think is True:
            kwargs["enable_thinking"] = True
        if request.preserve_thinking:
            kwargs["preserve_thinking"] = True
        if kwargs:
            payload["chat_template_kwargs"] = kwargs

    def _acquire_cache_lease(self, request: LLMRequest, payload: dict):
        # No cache_prompt/id_slot on this server: caching is automatic
        # by prefix/history and conversations park in host RAM. Sending
        # llama.cpp slot fields here would be unaccepted noise.
        return None

    def list_models(
        self, base_url: Optional[str] = None, api_key: Optional[str] = None,
        timeout: float = 5.0,
    ) -> ModelDiscoveryResult:
        base = base_url or DEFAULT_RUSTINGSTRATA_URL
        # /props shape is llama-server-compatible; reuse the validated
        # parser/probe (cached, fail-safe) instead of a second protocol.
        props = probe_llamacpp(base, api_key, timeout=min(timeout, 2.0),
                               force=True)
        result = super().list_models(base, api_key, timeout)
        if result.status == ProviderDiscoveryStatus.SUCCESS and result.models:
            loaded_id = props.model_id if props is not None else None
            enriched = []
            for index, model in enumerate(result.models):
                # /v1/models lists the loaded model first; /props names
                # it by alias when it can. Only that one gets n_ctx.
                loaded = (
                    model.id == loaded_id if loaded_id else index == 0)
                enriched.append(_enrich_strata_descriptor(
                    model, loaded=loaded, props=props))
            result.models = enriched
            with _DISCOVERED_MODELS_LOCK:
                for model in result.models:
                    _DISCOVERED_MODELS_CACHE[
                        (openai_models_url(base), model.id)] = model
            return result
        if props is not None:
            # /v1/models unavailable but /props answered: one loaded
            # model, named by /props, with its real window.
            descriptor = _enrich_strata_descriptor(
                descriptor_from_props(props, provider_id="rustingstrata"),
                loaded=True, props=props)
            return ModelDiscoveryResult(
                status=ProviderDiscoveryStatus.SUCCESS, models=[descriptor])
        result.models = [
            replace(model, provider_id="rustingstrata")
            for model in result.models
        ]
        return result

    def health(
        self, base_url: Optional[str] = None, api_key: Optional[str] = None,
        timeout: float = 5.0,
    ) -> ProviderHealth:
        """GET /health first (cheap, no model switch), discovery fallback."""
        base = base_url or DEFAULT_RUSTINGSTRATA_URL
        start = time.monotonic()
        headers = {"User-Agent": "Kitt-Agent-CLI"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            req = urllib.request.Request(
                f"{server_root(base)}/health", headers=headers)
            with secure_urlopen(
                    req, timeout=max(0.1, min(timeout, 5.0))) as resp:
                raw = resp.read(65537)
                status = resp.status
            latency = (time.monotonic() - start) * 1000
            if status == 200:
                unloaded = False
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                    unloaded = bool(
                        isinstance(data, dict) and data.get("unloaded"))
                except (ValueError, UnicodeDecodeError):
                    data = {}
                return ProviderHealth(
                    status="healthy", latency_ms=latency,
                    authenticated=True,
                    models_available=0 if unloaded else 1,
                )
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return ProviderHealth(
                    status="unhealthy",
                    latency_ms=(time.monotonic() - start) * 1000,
                    authenticated=False, models_available=0,
                    error_code="AUTH_INVALID",
                )
        except Exception:
            pass  # fall through to discovery-based health
        result = self.list_models(base, api_key, timeout)
        latency = (time.monotonic() - start) * 1000
        if result.status == ProviderDiscoveryStatus.SUCCESS:
            return ProviderHealth(
                status="healthy", latency_ms=latency, authenticated=True,
                models_available=len(result.models),
            )
        return ProviderHealth(
            status="unreachable", latency_ms=latency, authenticated=False,
            models_available=0, error_code=result.status.value,
        )
