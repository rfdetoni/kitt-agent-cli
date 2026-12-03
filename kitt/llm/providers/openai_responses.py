"""OpenAI Responses protocol runtime adapter."""
from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from typing import Iterator, List, Optional

from kitt.llm.domain import (
    ModelDescriptor,
    ModelDiscoveryResult,
    ProviderDiscoveryStatus,
    ProviderHealth,
    ProviderTimeoutError,
    ProviderConnectionError,
    ProviderProtocolError,
    ProviderOutputLimitError,
)
from kitt.llm.http_security import secure_urlopen
from kitt.llm.providers.base import LLMRequest, handle_http_error

DEFAULT_OPENAI_URL = "https://api.openai.com"


class OpenAIResponsesAdapter:
    """Adapter for OpenAI Responses API (/v1/responses)."""

    def __init__(self, *, chatgpt_plan: bool = False):
        self.chatgpt_plan = chatgpt_plan

    def stream(self, request: LLMRequest) -> Iterator[str]:
        base = (request.base_url or DEFAULT_OPENAI_URL).rstrip("/")
        if base.endswith("/responses"):
            url = base
        elif base.endswith("/v1"):
            url = f"{base}/responses"
        else:
            url = f"{base}/v1/responses"

        if self.chatgpt_plan and (base not in {DEFAULT_OPENAI_URL, DEFAULT_OPENAI_URL + "/v1"} or not request.api_key):
            raise ProviderProtocolError("ChatGPT plan requires official endpoint and authorized credential")

        formatted_messages = []
        if request.system_prompt:
            formatted_messages.append({"role": "developer" if self.chatgpt_plan else "system",
                                       "content": request.system_prompt})
        for message in request.messages:
            item = dict(message)
            if self.chatgpt_plan and item.get("role") == "system":
                item["role"] = "developer"
            formatted_messages.append(item)

        payload = {
            "model": request.model,
            "input": formatted_messages,
            "stream": True,
            "store": False,
        }
        # ChatGPT-plan admission rejects max_output_tokens and temperature.
        # Preserve conventional API controls outside this explicit mode.
        if not self.chatgpt_plan:
            payload["max_output_tokens"] = request.max_output_tokens
            if request.temperature != 0:
                payload["temperature"] = request.temperature

        headers = {"Content-Type": "application/json"}
        if request.api_key:
            headers["Authorization"] = f"Bearer {request.api_key}"
        headers.update(request.extra_headers)

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
        )

        stream_complete = False
        output_limited = False
        try:
            with secure_urlopen(req, timeout=request.timeout_seconds) as resp:
                for line in resp:
                    line_str = line.decode("utf-8").strip()
                    if not line_str.startswith("data: "):
                        continue
                    data_content = line_str[6:]
                    if data_content == "[DONE]":
                        if not self.chatgpt_plan:
                            stream_complete = True
                        break
                    try:
                        chunk = json.loads(data_content)
                    except json.JSONDecodeError:
                        continue
                    event_type = str(chunk.get("type") or "")
                    if event_type == "response.completed" or (
                        event_type == "response.done" and not self.chatgpt_plan
                    ):
                        stream_complete = True
                        response = chunk.get("response")
                        if isinstance(response, dict):
                            details = response.get("incomplete_details")
                            reason = details.get("reason") if isinstance(details, dict) else None
                            output_limited = (
                                str(response.get("status") or "").lower() == "incomplete"
                                and str(reason or "").lower() in {"max_output_tokens", "max_tokens"}
                            )
                    elif event_type == "response.incomplete":
                        if self.chatgpt_plan:
                            raise ProviderProtocolError("ChatGPT plan response incomplete")
                        stream_complete = True
                        response = chunk.get("response")
                        details = response.get("incomplete_details") if isinstance(response, dict) else None
                        reason = details.get("reason") if isinstance(details, dict) else None
                        output_limited = str(reason or "").lower() in {"max_output_tokens", "max_tokens"}
                    elif event_type in {"response.failed", "error"}:
                        response = chunk.get("response")
                        error = response.get("error") if isinstance(response, dict) else chunk.get("error")
                        code = error.get("code") if isinstance(error, dict) else chunk.get("code")
                        safe = code if isinstance(code, str) and code.replace("_", "").isalnum() and len(code) <= 96 else event_type
                        raise ProviderProtocolError(f"OpenAI Responses stream reported {safe}")
                    if self.chatgpt_plan and event_type != "response.output_text.delta":
                        continue
                    delta = chunk.get("output_text_delta", "")
                    if not isinstance(delta, str) or not delta:
                        raw_delta = chunk.get("delta")
                        if isinstance(raw_delta, str):
                            delta = raw_delta
                        elif isinstance(raw_delta, dict):
                            delta = raw_delta.get("text", "")
                    if isinstance(delta, str) and delta:
                        yield delta
            if output_limited:
                raise ProviderOutputLimitError(
                    "OpenAI Responses output stopped because the configured token limit was reached"
                )
            if not stream_complete:
                raise ProviderProtocolError(
                    "OpenAI Responses stream ended before a completion marker"
                )
        except socket.timeout as exc:
            raise ProviderTimeoutError(f"OpenAI Responses request timed out after {request.timeout_seconds}s") from exc
        except urllib.error.HTTPError as e:
            handle_http_error(e, url)
        except urllib.error.URLError as e:
            if isinstance(e.reason, socket.timeout):
                raise ProviderTimeoutError(f"OpenAI Responses request timed out after {request.timeout_seconds}s") from e
            raise ProviderConnectionError(f"Could not connect to endpoint at {url}: {e}") from e

    def list_models(
        self, base_url: Optional[str] = None, api_key: Optional[str] = None, timeout: float = 5.0
    ) -> ModelDiscoveryResult:
        base = (base_url or DEFAULT_OPENAI_URL).rstrip("/")
        if self.chatgpt_plan and (base not in {DEFAULT_OPENAI_URL, DEFAULT_OPENAI_URL + "/v1"} or not api_key):
            return ModelDiscoveryResult(status=ProviderDiscoveryStatus.AUTH_REQUIRED)
        url = f"{base}/v1/models" if not base.endswith("/v1") else f"{base}/models"
        headers = {"User-Agent": "Kitt-Agent-CLI"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        req = urllib.request.Request(url, headers=headers)
        try:
            with secure_urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                plan_catalog = isinstance(data, dict) and isinstance(data.get("models"), list)
                raw_data = data["models"] if plan_catalog else (
                    data.get("data", []) if isinstance(data, dict) else data
                )
                models: List[ModelDescriptor] = []
                if isinstance(raw_data, list):
                    for item in raw_data:
                        if not isinstance(item, dict):
                            continue
                        if plan_catalog:
                            if item.get("visibility") != "list":
                                continue
                            mid = item.get("slug")
                            name = item.get("display_name") or mid
                        else:
                            mid = item.get("id") or item.get("name")
                            name = mid
                        if isinstance(mid, str) and mid:
                            models.append(
                                ModelDescriptor(
                                    provider_id="openai",
                                    id=mid,
                                    name=name if isinstance(name, str) else mid,
                                    raw_metadata=item,
                                )
                            )
                if not models:
                    return ModelDiscoveryResult(status=ProviderDiscoveryStatus.NO_MODELS, models=[])
                return ModelDiscoveryResult(status=ProviderDiscoveryStatus.SUCCESS, models=models)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                return ModelDiscoveryResult(status=ProviderDiscoveryStatus.AUTH_INVALID)
            if e.code == 429:
                return ModelDiscoveryResult(status=ProviderDiscoveryStatus.RATE_LIMITED)
            return ModelDiscoveryResult(status=ProviderDiscoveryStatus.UNREACHABLE)
        except (socket.timeout, TimeoutError):
            return ModelDiscoveryResult(status=ProviderDiscoveryStatus.TIMEOUT)
        except Exception:
            return ModelDiscoveryResult(status=ProviderDiscoveryStatus.UNREACHABLE)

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
            status="unreachable",
            latency_ms=lat,
            authenticated=False,
            models_available=0,
            error_code=res.status.value,
        )
