"""Official ChatGPT plan Responses transport, text-only preview."""
import json
import time
import urllib.error
from urllib.request import Request

from kitt.llm.chatgpt_plan_auth import access_token, RESOURCE
from kitt.llm.domain import (
    ModelDescriptor, ModelDiscoveryResult, ProviderAuthError, ProviderCapabilityError,
    ProviderDiscoveryStatus, ProviderHealth, ProviderProtocolError, ProviderRateLimitError,
)
from kitt.llm.http_security import secure_urlopen


def _check(base, api_key):
    if base not in (None, "", "https://api.openai.com", RESOURCE) or api_key:
        raise ProviderAuthError("ChatGPT plan uses only its own OAuth connection and official endpoint")


def _request(path, timeout, payload=None):
    token = access_token()
    raw = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    if raw is not None and len(raw) > 2 * 1024 * 1024:
        raise ProviderCapabilityError("ChatGPT plan request too large")
    return secure_urlopen(Request(RESOURCE + path, data=raw, headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
        "Accept": "text/event-stream" if raw is not None else "application/json",
    }), timeout=timeout)


def _error(exc):
    status = exc.code
    exc.close()
    if status in (401, 403):
        return ProviderAuthError("ChatGPT plan authorization or entitlement rejected; check account access")
    if status == 429:
        return ProviderRateLimitError("ChatGPT plan usage limit; manage usage in ChatGPT settings")
    return ProviderProtocolError(f"ChatGPT plan HTTP {status}; request not replayed")


class ChatGPTPlanAdapter:
    def stream(self, request):
        _check(request.base_url, request.api_key)
        if request.tool_definitions or request.response_format or request.context_envelope:
            raise ProviderCapabilityError("ChatGPT plan preview supports plain text requests only")
        inputs = []
        for item in request.messages:
            if (not isinstance(item, dict) or item.get("role") not in {"system", "developer", "user", "assistant"}
                    or not isinstance(item.get("content"), str) or item.get("tool_calls")):
                raise ProviderCapabilityError("Unsupported ChatGPT plan message")
            role = "developer" if item["role"] == "system" else item["role"]
            inputs.append({"role": role, "content": item["content"]})
        payload = {"model": request.model, "input": inputs, "store": False, "stream": True}
        if request.system_prompt:
            payload["instructions"] = request.system_prompt
        try:
            with _request("/responses", request.timeout_seconds, payload) as response:
                for line in response:
                    if not line.startswith(b"data:"):
                        continue
                    raw = line[5:].strip()
                    if raw == b"[DONE]":
                        break
                    event = json.loads(raw)
                    kind = event.get("type")
                    if kind == "response.output_text.delta" and isinstance(event.get("delta"), str):
                        yield event["delta"]
                    elif kind == "response.completed":
                        result = event.get("response", {})
                        if result.get("status") != "completed":
                            raise ProviderProtocolError("ChatGPT plan response not completed")
                        usage = result.get("usage")
                        if request.usage_callback and isinstance(usage, dict):
                            mapped = {}
                            for source, dest in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens"), ("total_tokens", "total_tokens")):
                                if type(usage.get(source)) is int and usage[source] >= 0:
                                    mapped[dest] = usage[source]
                            if mapped:
                                request.usage_callback(mapped)
                        return
                    elif kind in {"response.failed", "response.incomplete", "error"}:
                        error = event.get("response", {}).get("error") or event.get("error") or {}
                        if isinstance(error, dict) and error.get("code") in {"subscription_sharing_usage_limit_exceeded", "subscription_sharing_usage_unavailable"}:
                            raise ProviderRateLimitError("ChatGPT plan usage unavailable; manage usage in ChatGPT settings")
                        raise ProviderProtocolError("ChatGPT plan generation failed or incomplete")
            raise ProviderProtocolError("ChatGPT plan stream ended before completion")
        except urllib.error.HTTPError as exc:
            raise _error(exc) from None
        except (OSError, ValueError, AttributeError):
            raise ProviderProtocolError("ChatGPT plan response invalid or outcome unknown; not replayed") from None

    def list_models(self, base_url=None, api_key=None, timeout=5.0):
        try:
            _check(base_url, api_key)
            with _request("/models", timeout) as response:
                payload = json.loads(response.read())
            rows = payload.get("models")
            if not isinstance(rows, list):
                return ModelDiscoveryResult(ProviderDiscoveryStatus.INVALID_RESPONSE)
            models = [ModelDescriptor(provider_id="chatgpt-plan", id=row["slug"],
                       name=row.get("display_name") or row["slug"], supports_tools=False,
                       supports_temperature=False, context_window=None, max_output_tokens=None)
                      for row in rows[:4096] if isinstance(row, dict) and row.get("visibility") == "list"
                      and isinstance(row.get("slug"), str) and row["slug"]]
            return ModelDiscoveryResult(ProviderDiscoveryStatus.SUCCESS if models else ProviderDiscoveryStatus.NO_MODELS, models)
        except ProviderAuthError:
            return ModelDiscoveryResult(ProviderDiscoveryStatus.AUTH_REQUIRED)
        except urllib.error.HTTPError as exc:
            error = _error(exc)
            return ModelDiscoveryResult(ProviderDiscoveryStatus.AUTH_REQUIRED if isinstance(error, ProviderAuthError)
                                        else ProviderDiscoveryStatus.RATE_LIMITED if isinstance(error, ProviderRateLimitError)
                                        else ProviderDiscoveryStatus.UNREACHABLE)
        except (OSError, ValueError, AttributeError):
            return ModelDiscoveryResult(ProviderDiscoveryStatus.INVALID_RESPONSE)

    def health(self, base_url=None, api_key=None, timeout=5.0):
        start = time.monotonic()
        result = self.list_models(base_url, api_key, timeout)
        ok = result.status in {ProviderDiscoveryStatus.SUCCESS, ProviderDiscoveryStatus.NO_MODELS}
        return ProviderHealth(status="healthy" if ok else "unhealthy",
                              latency_ms=(time.monotonic()-start)*1000,
                              authenticated=True if ok else False if result.status == ProviderDiscoveryStatus.AUTH_REQUIRED else None,
                              models_available=len(result.models) if ok else None,
                              error_code=None if ok else result.status.value)
