"""llama.cpp server adapter (OpenAI-compat wire + native discovery).

Discovery mirrors Ollama's ``/api/show`` interface: ``list_models``
returns descriptors carrying the real per-slot context window and
capabilities, here sourced from ``GET /props`` merged over
``/v1/models``. Streaming reuses the OpenAI chat adapter, which adds
``cache_prompt``/pinned ``id_slot`` once /props has positively
identified the server (see ``local_server``).
"""
from __future__ import annotations

import time
from dataclasses import replace
from typing import Optional

from kitt.domain.providers import (
    ModelDiscoveryResult,
    ProviderDiscoveryStatus,
    ProviderHealth,
)
from kitt.adapters.providers.backends.local_server import (
    DEFAULT_LLAMACPP_URL,
    descriptor_from_props,
    enrich_descriptor_with_props,
    probe_llamacpp,
)
from kitt.adapters.providers.backends.openai_chat import (
    _DISCOVERED_MODELS_CACHE,
    _DISCOVERED_MODELS_LOCK,
    OpenAIChatAdapter,
    openai_models_url,
)


class LlamaCppAdapter(OpenAIChatAdapter):
    """Adapter for a llama.cpp server (llama-server)."""

    def list_models(
        self, base_url: Optional[str] = None, api_key: Optional[str] = None,
        timeout: float = 5.0,
    ) -> ModelDiscoveryResult:
        base = base_url or DEFAULT_LLAMACPP_URL
        props = probe_llamacpp(base, api_key, timeout=min(timeout, 2.0), force=True)
        result = super().list_models(base, api_key, timeout)
        if props is None:
            # Old build without /props (or not llama.cpp at all): plain
            # OpenAI-compat discovery, no capability promotion.
            for idx, model in enumerate(result.models):
                result.models[idx] = replace(model, provider_id="llamacpp")
            return result
        if result.status == ProviderDiscoveryStatus.SUCCESS and result.models:
            result.models = [
                enrich_descriptor_with_props(
                    _with_provider(model), props)
                for model in result.models
            ]
            with _DISCOVERED_MODELS_LOCK:
                for model in result.models:
                    _DISCOVERED_MODELS_CACHE[
                        (openai_models_url(base), model.id)] = model
            return result
        # /v1/models unavailable but /props answered: the server serves
        # exactly one model, which /props names.
        return ModelDiscoveryResult(
            status=ProviderDiscoveryStatus.SUCCESS,
            models=[descriptor_from_props(props)],
        )

    def health(
        self, base_url: Optional[str] = None, api_key: Optional[str] = None,
        timeout: float = 5.0,
    ) -> ProviderHealth:
        start = time.monotonic()
        res = self.list_models(base_url, api_key, timeout)
        lat = (time.monotonic() - start) * 1000
        if res.status == ProviderDiscoveryStatus.SUCCESS:
            return ProviderHealth(
                status="healthy", latency_ms=lat, authenticated=True,
                models_available=len(res.models),
            )
        return ProviderHealth(
            status="unreachable", latency_ms=lat, authenticated=False,
            models_available=0, error_code=res.status.value,
        )


def _with_provider(model):
    return replace(model, provider_id="llamacpp")
