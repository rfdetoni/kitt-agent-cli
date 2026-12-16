"""Google Gemini native protocol runtime adapter."""
from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Iterator, List, Optional, Tuple

from kitt.domain.providers import (
    ModelDescriptor,
    ModelDiscoveryResult,
    ProviderDiscoveryStatus,
    ProviderHealth,
    ProviderTimeoutError,
    ProviderConnectionError,
    ProviderProtocolError,
    ProviderOutputLimitError,
    ProviderContextOverflowError,
)
from kitt.adapters.providers.http_security import secure_urlopen, sanitize_remote_text
from kitt.adapters.providers.backends.base import handle_http_error, is_context_overflow_message
from kitt.adapters.providers.tool_messages import (
    gemini_tools_from_definitions,
    normalize_gemini_contents,
)
from kitt.domain.providers import LLMRequest
from kitt.domain.tool_protocol import MAX_PACKED_ACTIONS, format_tool_call_bridge

DEFAULT_GEMINI_URL = "https://generativelanguage.googleapis.com"


def _bounded_int(value: Any) -> int:
    return value if type(value) is int and 0 <= value <= 1_000_000_000 else 0


class GeminiAdapter:
    """Adapter for Google Gemini native generateContent API (/v1beta/models/{model}:streamGenerateContent)."""

    def stream(self, request: LLMRequest) -> Iterator[str]:
        base = (request.base_url or DEFAULT_GEMINI_URL).rstrip("/")
        model_name = request.model
        if not model_name.startswith("models/"):
            model_path = f"models/{model_name}"
        else:
            model_path = model_name

        url = f"{base}/v1beta/{model_path}:streamGenerateContent?alt=sse"

        system_instruction = None
        if request.system_prompt:
            system_instruction = {"parts": [{"text": request.system_prompt}]}

        tools = gemini_tools_from_definitions(request.tool_definitions) if request.tool_definitions else []
        allowed_names = (
            {d["name"] for d in tools[0].get("functionDeclarations", [])}
            if tools else set()
        )
        if tools:
            contents = normalize_gemini_contents(request.messages)
        else:
            contents = []
            for m in request.messages:
                role = "user" if m.get("role") in ("user", "human") else "model"
                contents.append({"role": role, "parts": [{"text": m.get("content", "")}]})

        payload = {
            "contents": contents,
            "generationConfig": {
                "temperature": request.temperature,
                "maxOutputTokens": request.max_output_tokens,
            },
        }
        if system_instruction:
            payload["systemInstruction"] = system_instruction
        if tools:
            payload["tools"] = tools

        if request.response_format == "json":
            payload["generationConfig"]["responseMimeType"] = "application/json"

        headers = {"Content-Type": "application/json"}
        if request.api_key:
            headers["x-goog-api-key"] = request.api_key
        headers.update(request.extra_headers)

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
        )

        stream_complete = False
        output_limited = False
        usage_state = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}
        pending_tool_calls: List[Tuple[str, Dict[str, Any]]] = []
        try:
            with secure_urlopen(req, timeout=request.timeout_seconds) as resp:
                for line in resp:
                    line_str = line.decode("utf-8").strip()
                    if line_str.startswith("data: "):
                        data_content = line_str[6:]
                        try:
                            chunk = json.loads(data_content)
                        except json.JSONDecodeError:
                            continue
                        err = chunk.get("error")
                        if isinstance(err, dict):
                            raw_msg = f"{err.get('status') or ''} {err.get('message') or ''}".strip()
                            clean = sanitize_remote_text(raw_msg or "Gemini stream error")
                            if is_context_overflow_message(raw_msg):
                                raise ProviderContextOverflowError(f"Provider context overflow ({clean})")
                            raise ProviderProtocolError(f"Gemini stream error: {clean}")
                        um = chunk.get("usageMetadata")
                        if isinstance(um, dict):
                            if "promptTokenCount" in um:
                                usage_state["prompt_tokens"] = _bounded_int(um.get("promptTokenCount"))
                            if "candidatesTokenCount" in um:
                                usage_state["completion_tokens"] = _bounded_int(um.get("candidatesTokenCount"))
                            if "cachedContentTokenCount" in um:
                                usage_state["cached_tokens"] = _bounded_int(um.get("cachedContentTokenCount"))
                        candidates = chunk.get("candidates", [])
                        if candidates:
                            candidate = candidates[0]
                            finish_reason = str(candidate.get("finishReason") or "").upper()
                            if finish_reason and finish_reason != "FINISH_REASON_UNSPECIFIED":
                                stream_complete = True
                                output_limited = finish_reason in {"MAX_TOKENS", "MAX_OUTPUT_TOKENS"}
                            parts = candidate.get("content", {}).get("parts", [])
                            for p in parts:
                                if not isinstance(p, dict):
                                    continue
                                fc = p.get("functionCall")
                                if isinstance(fc, dict) and len(pending_tool_calls) < MAX_PACKED_ACTIONS:
                                    name = fc.get("name")
                                    args = fc.get("args") if fc.get("args") is not None else {}
                                    if isinstance(name, str) and name in allowed_names and isinstance(args, dict):
                                        pending_tool_calls.append((name, args))
                                    continue
                                txt = p.get("text", "")
                                if txt:
                                    yield txt
            if request.usage_callback is not None and (
                usage_state["prompt_tokens"] > 0 or usage_state["completion_tokens"] > 0
            ):
                usage_payload: Dict[str, Any] = {
                    "prompt_tokens": usage_state["prompt_tokens"],
                    "completion_tokens": usage_state["completion_tokens"],
                }
                if usage_state["cached_tokens"] > 0:
                    usage_payload["prompt_tokens_details"] = {"cached_tokens": usage_state["cached_tokens"]}
                request.usage_callback(usage_payload)
            if pending_tool_calls:
                stream_complete = True
                yield "".join(
                    format_tool_call_bridge(name, args, f"gemini_call_{idx}")
                    for idx, (name, args) in enumerate(pending_tool_calls, 1)
                )
            if output_limited:
                raise ProviderOutputLimitError(
                    "Gemini output stopped because the configured token limit was reached"
                )
            if not stream_complete:
                raise ProviderProtocolError(
                    "Gemini stream ended before an explicit finish reason"
                )
        except socket.timeout as exc:
            raise ProviderTimeoutError(f"Gemini request timed out after {request.timeout_seconds}s") from exc
        except urllib.error.HTTPError as e:
            handle_http_error(e, url)
        except urllib.error.URLError as e:
            if isinstance(e.reason, socket.timeout):
                raise ProviderTimeoutError(f"Gemini request timed out after {request.timeout_seconds}s") from e
            raise ProviderConnectionError(f"Could not connect to Gemini endpoint at {url}: {e}") from e

    def list_models(
        self, base_url: Optional[str] = None, api_key: Optional[str] = None, timeout: float = 5.0
    ) -> ModelDiscoveryResult:
        base = (base_url or DEFAULT_GEMINI_URL).rstrip("/")
        url = f"{base}/v1beta/models"
        headers = {"User-Agent": "Kitt-Agent-CLI"}
        if api_key:
            headers["x-goog-api-key"] = api_key

        req = urllib.request.Request(url, headers=headers)
        try:
            with secure_urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                models_raw = data.get("models", [])
                models: List[ModelDescriptor] = []
                for m in models_raw:
                    if isinstance(m, dict):
                        methods = m.get("supportedGenerationMethods", [])
                        if not methods or "generateContent" in methods:
                            m_name = m.get("name", "")
                            if m_name.startswith("models/"):
                                m_name = m_name[7:]
                            if m_name:
                                models.append(
                                    ModelDescriptor(
                                        provider_id="gemini",
                                        id=m_name,
                                        name=m.get("displayName") or m_name,
                                        raw_metadata=m,
                                    )
                                )
                if not models:
                    return ModelDiscoveryResult(status=ProviderDiscoveryStatus.NO_MODELS, models=[])
                return ModelDiscoveryResult(status=ProviderDiscoveryStatus.SUCCESS, models=models)
        except socket.timeout:
            return ModelDiscoveryResult(status=ProviderDiscoveryStatus.TIMEOUT, message="Request timed out")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                return ModelDiscoveryResult(status=ProviderDiscoveryStatus.AUTH_INVALID, message=str(e))
            elif e.code == 429:
                return ModelDiscoveryResult(status=ProviderDiscoveryStatus.RATE_LIMITED, message=str(e))
            return ModelDiscoveryResult(status=ProviderDiscoveryStatus.UNREACHABLE, message=str(e))
        except Exception as e:
            return ModelDiscoveryResult(status=ProviderDiscoveryStatus.UNREACHABLE, message=str(e))

    def health(
        self, base_url: Optional[str] = None, api_key: Optional[str] = None, timeout: float = 5.0
    ) -> ProviderHealth:
        start = time.monotonic()
        res = self.list_models(base_url, api_key, timeout)
        lat = (time.monotonic() - start) * 1000
        if res.status == ProviderDiscoveryStatus.SUCCESS:
            return ProviderHealth(
                status="healthy",
                latency_ms=lat,
                authenticated=True,
                models_available=len(res.models),
            )
        return ProviderHealth(
            status="unhealthy" if res.status == ProviderDiscoveryStatus.AUTH_INVALID else "unreachable",
            latency_ms=lat,
            authenticated=res.status != ProviderDiscoveryStatus.AUTH_INVALID,
            models_available=0,
            error_code=res.status.value,
        )
