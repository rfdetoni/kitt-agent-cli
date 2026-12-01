"""OpenCode V2 stateless text generation using its own configured connections.

This adapter does not launch an agent, request credentials, or execute tools.
The local server must be explicitly configured and protected by its own password.
"""
from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from kitt.llm.domain import (
    ModelDescriptor, ModelDiscoveryResult, ProviderAuthError,
    ProviderCapabilityError, ProviderDiscoveryStatus, ProviderHealth,
    ProviderProtocolError, ProviderModelNotFoundError, ProviderRateLimitError,
)
from kitt.llm.http_security import secure_urlopen
from kitt.llm.providers.base import LLMRequest

_MAX_BYTES = 2 * 1024 * 1024
_DEFAULT = "http://127.0.0.1:4096"


def _origin(base_url):
    try:
        parsed = urlsplit(base_url or _DEFAULT)
        port = parsed.port
    except ValueError as exc:
        raise ProviderAuthError("Invalid OpenCode server address") from exc
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1"}
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
            or port is None):
        raise ProviderAuthError("OpenCode requires an explicit numeric loopback HTTP origin")
    host = "[::1]" if parsed.hostname == "::1" else "127.0.0.1"
    return f"http://{host}:{port}"


def _request(base_url, password, path, timeout, payload=None):
    origin = _origin(base_url)
    if not isinstance(password, str) or not password.strip():
        raise ProviderAuthError("Configure the OpenCode server password in KITT")
    authorization = base64.b64encode(("opencode:" + password).encode()).decode("ascii")
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    if body is not None and len(body) > _MAX_BYTES:
        raise ProviderCapabilityError("OpenCode request exceeds the size limit")
    req = urllib.request.Request(origin + path, data=body, headers={
        "Authorization": "Basic " + authorization,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }, method="GET" if body is None else "POST")
    try:
        with secure_urlopen(req, timeout=timeout, local_only=True, max_body_bytes=_MAX_BYTES) as response:
            value = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        if code in (401, 403):
            raise ProviderAuthError("OpenCode server authentication failed") from None
        if code == 404:
            raise ProviderModelNotFoundError("OpenCode V2 endpoint or selected model unavailable") from None
        if code == 422:
            raise ProviderCapabilityError("OpenCode selected model does not support this generation") from None
        if code == 429:
            raise ProviderRateLimitError("OpenCode provider rate limited") from None
        raise ProviderProtocolError(f"OpenCode request failed (HTTP {code}); not replayed") from None
    except (OSError, ValueError, UnicodeError):
        # No automatic retry/fallback after a potentially accepted POST.
        raise ProviderProtocolError("OpenCode request failed or outcome unknown; not replayed") from None
    return value


def _model_ref(model):
    if not isinstance(model, str) or "/" not in model or len(model) > 512:
        raise ProviderCapabilityError("Select an OpenCode model as provider/model")
    provider, model_id = model.split("/", 1)
    if not provider or not model_id or any(ord(c) < 32 for c in model):
        raise ProviderCapabilityError("Invalid OpenCode model reference")
    return {"providerID": provider, "id": model_id}


class OpenCodeAgentAdapter:
    """A text-only, buffered provider, deliberately not a full agent delegate."""

    def stream(self, request: LLMRequest):
        if request.tool_definitions or request.response_format or request.context_envelope:
            raise ProviderCapabilityError("OpenCode stateless text does not support native tools or structured context")
        messages = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})
        for message in request.messages:
            if (not isinstance(message, dict) or message.get("role") not in {"system", "user", "assistant"}
                    or not isinstance(message.get("content"), str) or message.get("tool_calls")
                    or message.get("function_call")):
                raise ProviderCapabilityError("OpenCode stateless text accepts plain text messages only")
            messages.append({"role": message["role"], "content": message["content"]})
        # OpenCode's documented one-shot endpoint takes a single prompt.
        # Explicit role transcript encoding is not native role separation.
        prompt = "Respond to the final user request in the following JSON conversation transcript.\n" + json.dumps(messages, ensure_ascii=False)
        value = _request(request.base_url, request.api_key, "/api/experimental/generate/text",
                         request.timeout_seconds, {"model": _model_ref(request.model), "prompt": prompt})
        data = value.get("data") if isinstance(value, dict) else None
        text = data.get("text") if isinstance(data, dict) else None
        if not isinstance(text, str) or not text.strip():
            raise ProviderProtocolError("OpenCode returned no verified text")
        tokens = data.get("tokens")
        if request.usage_callback and isinstance(tokens, dict):
            usage = {}
            for src, dest in (("input", "prompt_tokens"), ("output", "completion_tokens")):
                if type(tokens.get(src)) is int and tokens[src] >= 0:
                    usage[dest] = tokens[src]
            if len(usage) == 2:
                usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
            if usage:
                request.usage_callback(usage)
        yield text

    def list_models(self, base_url=None, api_key=None, timeout=5.0):
        try:
            value = _request(base_url, api_key, "/api/model", timeout)
            rows = value.get("data") if isinstance(value, dict) else None
            if isinstance(rows, dict):
                rows = rows.get("models")
            if rows is None and isinstance(value, dict):
                rows = value.get("models")
            if not isinstance(rows, list):
                return ModelDiscoveryResult(ProviderDiscoveryStatus.INVALID_RESPONSE,
                                            message="Unrecognized OpenCode V2 model catalog")
            models = []
            seen = set()
            for row in rows[:4096]:
                if not isinstance(row, dict):
                    continue
                provider, model_id = row.get("providerID"), row.get("id")
                if not isinstance(provider, str) or not isinstance(model_id, str) or not provider or not model_id:
                    continue
                identity = provider + "/" + model_id
                if identity in seen or len(identity) > 512:
                    continue
                seen.add(identity)
                models.append(ModelDescriptor(
                    provider_id="opencode-agent", id=identity, name=identity,
                    context_window=None, max_output_tokens=None, supports_tools=False,
                    supports_temperature=False, raw_metadata={"mode": "buffered-text"},
                ))
            return ModelDiscoveryResult(ProviderDiscoveryStatus.SUCCESS if models else ProviderDiscoveryStatus.NO_MODELS, models)
        except ProviderAuthError:
            return ModelDiscoveryResult(ProviderDiscoveryStatus.AUTH_REQUIRED)
        except ProviderModelNotFoundError:
            return ModelDiscoveryResult(ProviderDiscoveryStatus.UNSUPPORTED)
        except ProviderRateLimitError:
            return ModelDiscoveryResult(ProviderDiscoveryStatus.RATE_LIMITED)
        except ProviderProtocolError:
            return ModelDiscoveryResult(ProviderDiscoveryStatus.UNREACHABLE)

    def health(self, base_url=None, api_key=None, timeout=5.0):
        start = time.monotonic()
        result = self.list_models(base_url, api_key, timeout)
        healthy = result.status in {ProviderDiscoveryStatus.SUCCESS, ProviderDiscoveryStatus.NO_MODELS}
        return ProviderHealth(
            status="healthy" if healthy else "unhealthy",
            authenticated=True if healthy else False if result.status == ProviderDiscoveryStatus.AUTH_REQUIRED else None,
            latency_ms=(time.monotonic() - start) * 1000,
            models_available=len(result.models) if healthy else None,
            error_code=None if healthy else result.status.value,
        )
