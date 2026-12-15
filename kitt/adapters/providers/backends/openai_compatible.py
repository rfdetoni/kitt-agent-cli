"""Generic OpenAI-compatible protocol adapter."""
from __future__ import annotations

from dataclasses import replace
from typing import Iterator, Optional

from kitt.domain.providers import ModelDiscoveryResult, ProviderHealth
from kitt.domain.providers import LLMRequest
from kitt.adapters.providers.backends.openai_chat import OpenAIChatAdapter

# Provider ids whose endpoint is a local server worth probing for native
# discovery details. Cloud compatible endpoints are never probed.
_LOCAL_PROVIDER_IDS = frozenset({
    "lmstudio", "local", "localai", "vllm", "llamacpp", "llama.cpp",
})


class OpenAICompatibleAdapter(OpenAIChatAdapter):
    """Adapter for LM Studio, OpenRouter, Groq, DeepSeek and compatible endpoints."""

    def __init__(
        self,
        default_base_url: str = "http://localhost:1234",
        provider_id: str = "openai-compatible",
    ):
        self.default_base_url = default_base_url
        self.provider_id = provider_id

    def stream(self, request: LLMRequest) -> Iterator[str]:
        if not request.base_url:
            request.base_url = self.default_base_url
        return super().stream(request)

    def list_models(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: float = 5.0,
    ) -> ModelDiscoveryResult:
        base = base_url or self.default_base_url
        result = super().list_models(base, api_key, timeout)
        result.models = [
            replace(model, provider_id=self.provider_id)
            for model in result.models
        ]
        if result.models and self.provider_id in _LOCAL_PROVIDER_IDS:
            result.models = self._enrich_local(result.models, base, api_key, timeout)
        return result

    def _enrich_local(self, models, base, api_key, timeout):
        """Native local discovery, fail-safe: llama.cpp /props first
        (promotes grammar + real n_ctx for a generic local backend that
        turns out to be llama.cpp), then LM Studio /api/v0/models
        loaded context lengths. No answer -> descriptors unchanged."""
        from kitt.adapters.providers.backends.local_server import (
            enrich_descriptor_with_props,
            fetch_lmstudio_contexts,
            probe_llamacpp,
        )

        props = probe_llamacpp(base, api_key, timeout=min(timeout, 1.0))
        if props is not None:
            return [enrich_descriptor_with_props(m, props) for m in models]
        if self.provider_id == "lmstudio":
            contexts = fetch_lmstudio_contexts(
                base, api_key, timeout=min(timeout, 1.0))
            if contexts:
                # LM Studio serves structured output (response_format
                # json_schema) protocol-level, like Ollama's format.
                return [
                    replace(m, context_window=contexts[m.id],
                            supports_json=True)
                    if m.id in contexts else m
                    for m in models
                ]
        return models

    def health(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: float = 5.0,
    ) -> ProviderHealth:
        return super().health(base_url or self.default_base_url, api_key, timeout)
