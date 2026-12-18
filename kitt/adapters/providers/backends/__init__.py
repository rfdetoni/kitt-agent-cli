"""Provider runtime adapters package."""
from dataclasses import replace

from kitt.domain.providers import LLMRequest
from kitt.adapters.providers.backends.ollama import OllamaAdapter
from kitt.adapters.providers.backends.openai_chat import OpenAIChatAdapter
from kitt.adapters.providers.backends.openai_responses import OpenAIResponsesAdapter
from kitt.adapters.providers.backends.anthropic import AnthropicAdapter
from kitt.adapters.providers.backends.gemini import GeminiAdapter
from kitt.adapters.providers.backends.openai_compatible import OpenAICompatibleAdapter
from kitt.adapters.providers.backends.llamacpp import LlamaCppAdapter
from kitt.adapters.providers.backends.rustingstrata import RustingStrataAdapter
from kitt.adapters.providers.backends.kitt_inference import KittInferenceAdapter
from kitt.adapters.providers.backends.kitt_reverse_proxy import KittReverseProxyAdapter as _NativeKittReverseProxyAdapter


_REASONING_HEADER = "x-kitt-reasoning-effort"


class KittReverseProxyAdapter(_NativeKittReverseProxyAdapter):
    """Reverse-proxy adapter that leaves reasoning entirely under WebChat control."""

    def stream(self, request: LLMRequest):
        if any(name.lower() == _REASONING_HEADER for name in request.extra_headers):
            request = replace(
                request,
                extra_headers={
                    name: value
                    for name, value in request.extra_headers.items()
                    if name.lower() != _REASONING_HEADER
                },
            )
        yield from super().stream(request)


__all__ = [
    "OllamaAdapter",
    "OpenAIChatAdapter",
    "OpenAIResponsesAdapter",
    "AnthropicAdapter",
    "GeminiAdapter",
    "OpenAICompatibleAdapter",
    "LlamaCppAdapter",
    "RustingStrataAdapter",
    "KittInferenceAdapter",
    "KittReverseProxyAdapter",
]
