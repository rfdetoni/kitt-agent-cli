"""Opt-in NeuralSplice gateway. The gateway, not the agent, owns inference routing."""
from dataclasses import replace
import ipaddress
import json
import urllib.parse
import urllib.request

from kitt.adapters.providers.backends.openai_chat import OpenAIChatAdapter
from kitt.adapters.providers.http_security import TransportCancelled, secure_urlopen
from kitt.domain.local_model import is_lan_ip
from kitt.domain.providers import ModelDiscoveryResult, ProviderAuthError, ProviderDiscoveryStatus


def neuralsplice_origin(base_url: str) -> str:
    from kitt.adapters.providers.endpoint_security import normalize_endpoint_origin

    try:
        origin = normalize_endpoint_origin(base_url)
        parsed = urllib.parse.urlsplit(base_url)
        host = parsed.hostname or ""
        ip = ipaddress.ip_address(host)
        if "%" in host or "\\" in base_url or not (ip.is_loopback or is_lan_ip(host)):
            raise ValueError("not a local IP")
        if parsed.path not in ("", "/", "/v1", "/v1/") or "?" in base_url or "#" in base_url:
            raise ValueError("invalid gateway path")
    except (TypeError, ValueError):
        raise ProviderAuthError("NeuralSplice requires a literal loopback or eligible private IP and root or /v1 path") from None
    return origin


def _capabilities(origin, api_key, timeout):
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        request = urllib.request.Request(origin + "/.well-known/oecp", headers=headers)
        with secure_urlopen(request, timeout=min(timeout, 1.0), local_only=True,
                            max_body_bytes=128 * 1024) as response:
            data = json.loads(response.read())
        if not isinstance(data, dict) or data.get("oecp_version") != "1.0":
            return {}
        models = data.get("models")
        if not isinstance(models, list) or len(models) > 256:
            return {}
        return {m["model_id"]: m for m in models if isinstance(m, dict)
                and isinstance(m.get("model_id"), str)}
    except TransportCancelled:
        raise
    except (OSError, ValueError, RuntimeError):
        return {}


class NeuralSpliceAdapter(OpenAIChatAdapter):
    """No remote engine redirects, slot guesses, draft layering or state exchange."""

    def _open_http(self, request, *, timeout):
        return secure_urlopen(request, timeout=timeout, local_only=True)

    def _prepare_payload(self, request, payload):
        # Cache keys and engine-specific flags are not part of the front door's
        # advertised standard API. Keep the exact message prefix instead.
        payload.pop("prompt_cache_key", None)

    def _acquire_cache_lease(self, request, payload):
        return None

    def stream(self, request):
        origin = neuralsplice_origin(request.base_url)
        yield from super().stream(replace(request, base_url=origin + "/v1"))

    def list_models(self, base_url=None, api_key=None, timeout=5.0):
        try:
            origin = neuralsplice_origin(base_url)
        except ProviderAuthError as exc:
            return ModelDiscoveryResult(ProviderDiscoveryStatus.AUTH_REQUIRED, message=str(exc))
        result = super().list_models(origin + "/v1", api_key, timeout)
        if not result.models:
            return result
        advertised = _capabilities(origin, api_key, timeout)
        models = []
        for model in result.models:
            # Never infer supported tool/grammar semantics from OECP verify
            # capabilities. Only use explicit standard API model metadata.
            meta = model.raw_metadata
            runtime = advertised.get(model.id, {})
            window = runtime.get("max_context")
            if not (type(window) is int and 0 < window <= 1_000_000_000):
                # The generic OpenAI descriptor substitutes a large default.
                # A gateway with no context declaration must leave it unknown.
                window = next((meta[key] for key in ("context_window", "context_length", "n_ctx", "max_model_len", "max_context_length")
                               if type(meta.get(key)) is int and 0 < meta[key] <= 1_000_000_000), None)
            capabilities = ("oecp-discovery",) if runtime else ()
            models.append(replace(
                model, provider_id="neuralsplice", context_window=window,
                supports_tools=meta.get("supports_tools") is True,
                supports_json=meta.get("supports_json") is True,
                supports_reasoning=meta.get("supports_reasoning") is True,
                supports_thinking=meta.get("supports_reasoning") is True,
                capabilities=capabilities,
            ))
        result.models = models
        return result
