"""Anthropic Messages protocol runtime adapter."""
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
    _SAFE_CALL_ID,
    anthropic_tools_from_definitions,
    normalize_anthropic_messages,
)
from kitt.domain.providers import LLMRequest
from kitt.domain.tool_protocol import MAX_PACKED_ACTIONS, format_tool_call_bridge

DEFAULT_ANTHROPIC_URL = "https://api.anthropic.com"
_MAX_TOOL_JSON_BYTES = 256 * 1024


def _bounded_int(value: Any) -> int:
    return value if type(value) is int and 0 <= value <= 1_000_000_000 else 0


class AnthropicAdapter:
    """Adapter for Anthropic Messages API (/v1/messages)."""

    def stream(self, request: LLMRequest) -> Iterator[str]:
        base = (request.base_url or DEFAULT_ANTHROPIC_URL).rstrip("/")
        url = f"{base}/v1/messages" if not base.endswith("/v1/messages") else base

        tools = anthropic_tools_from_definitions(request.tool_definitions) if request.tool_definitions else []
        allowed_names = {t["name"] for t in tools}
        if tools:
            formatted_messages = normalize_anthropic_messages(request.messages)
        else:
            formatted_messages = [
                {"role": m["role"], "content": m["content"]}
                for m in request.messages
                if m.get("role") != "system"
            ]
        if len(formatted_messages) >= 2:
            last_msg = dict(formatted_messages[-1])
            last_content = last_msg.get("content")
            if isinstance(last_content, str) and last_content:
                last_msg["content"] = [{"type": "text", "text": last_content, "cache_control": {"type": "ephemeral"}}]
                formatted_messages[-1] = last_msg
            elif isinstance(last_content, list) and last_content and isinstance(last_content[-1], dict):
                blocks = list(last_content)
                blocks[-1] = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
                last_msg["content"] = blocks
                formatted_messages[-1] = last_msg

        payload = {
            "model": request.model,
            "messages": formatted_messages,
            "stream": True,
            "max_tokens": request.max_output_tokens,
            "temperature": request.temperature,
        }
        if request.system_prompt:
            payload["system"] = [
                {
                    "type": "text",
                    "text": request.system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        if tools:
            payload["tools"] = tools

        headers = {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
        }
        if request.api_key:
            headers["x-api-key"] = request.api_key
        headers.update(request.extra_headers)

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
        )

        stream_complete = False
        output_limited = False
        usage_state = {
            "input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
            "output_tokens": 0,
        }
        active_tool_blocks: Dict[int, Dict[str, Any]] = {}
        pending_tool_calls: List[Tuple[str, str, Dict[str, Any]]] = []
        try:
            with secure_urlopen(req, timeout=request.timeout_seconds) as resp:
                for line in resp:
                    line_str = line.decode("utf-8").strip()
                    if not line_str.startswith("data: "):
                        continue
                    data_content = line_str[6:]
                    if data_content == "[DONE]":
                        stream_complete = True
                        break
                    try:
                        chunk = json.loads(data_content)
                    except json.JSONDecodeError:
                        continue
                    event_type = str(chunk.get("type") or "")
                    if event_type == "message_start":
                        msg_usage = chunk.get("message", {}).get("usage")
                        if isinstance(msg_usage, dict):
                            for key in usage_state:
                                if key in msg_usage:
                                    usage_state[key] = _bounded_int(msg_usage.get(key))
                        continue
                    if event_type == "message_stop":
                        stream_complete = True
                        continue
                    if event_type == "message_delta":
                        delta_usage = chunk.get("usage")
                        if isinstance(delta_usage, dict):
                            for key in usage_state:
                                if key in delta_usage:
                                    usage_state[key] = _bounded_int(delta_usage.get(key))
                        delta_meta = chunk.get("delta")
                        if isinstance(delta_meta, dict):
                            stop_reason = str(delta_meta.get("stop_reason") or "").lower()
                            if stop_reason:
                                stream_complete = True
                                output_limited = stop_reason in {"max_tokens", "max_output_tokens"}
                        continue
                    if event_type == "error":
                        err = chunk.get("error")
                        raw_msg = (
                            f"{err.get('type') or ''} {err.get('message') or ''}".strip()
                            if isinstance(err, dict)
                            else str(err or "Anthropic stream reported an error event")
                        )
                        clean = sanitize_remote_text(raw_msg)
                        if is_context_overflow_message(raw_msg):
                            raise ProviderContextOverflowError(f"Provider context overflow ({clean})")
                        raise ProviderProtocolError(f"Anthropic stream error: {clean}")
                    if event_type == "content_block_start":
                        idx = chunk.get("index")
                        block = chunk.get("content_block")
                        if isinstance(idx, int) and isinstance(block, dict) and block.get("type") == "tool_use":
                            active_tool_blocks[idx] = {
                                "id": str(block.get("id") or ""),
                                "name": str(block.get("name") or ""),
                                "buf": [],
                                "bytes": 0,
                                "input": block.get("input") if isinstance(block.get("input"), dict) else None,
                            }
                        continue
                    if event_type == "content_block_stop":
                        idx = chunk.get("index")
                        entry = active_tool_blocks.pop(idx, None) if isinstance(idx, int) else None
                        if entry is not None and len(pending_tool_calls) < MAX_PACKED_ACTIONS:
                            name = entry["name"]
                            if name in allowed_names:
                                raw_json = "".join(entry["buf"]).strip()
                                args: Any = None
                                if raw_json:
                                    try:
                                        args = json.loads(raw_json)
                                    except json.JSONDecodeError:
                                        args = None
                                elif entry["input"] is not None:
                                    args = entry["input"]
                                else:
                                    args = {}
                                if isinstance(args, dict):
                                    raw_id = entry["id"]
                                    call_id = (
                                        raw_id if _SAFE_CALL_ID.fullmatch(raw_id)
                                        else f"anthropic_call_{len(pending_tool_calls) + 1}"
                                    )
                                    pending_tool_calls.append((call_id, name, args))
                        continue
                    if event_type == "content_block_delta":
                        idx = chunk.get("index")
                        delta_obj = chunk.get("delta") or {}
                        if isinstance(delta_obj, dict) and delta_obj.get("type") == "input_json_delta" and idx in active_tool_blocks:
                            part = delta_obj.get("partial_json")
                            if isinstance(part, str) and part:
                                entry = active_tool_blocks[idx]
                                if entry["bytes"] + len(part) <= _MAX_TOOL_JSON_BYTES:
                                    entry["buf"].append(part)
                                    entry["bytes"] += len(part)
                            continue
                        delta = delta_obj.get("text", "") if isinstance(delta_obj, dict) else ""
                        if isinstance(delta, str) and delta:
                            yield delta
            prompt_tokens = (
                usage_state["input_tokens"]
                + usage_state["cache_creation_input_tokens"]
                + usage_state["cache_read_input_tokens"]
            )
            completion_tokens = usage_state["output_tokens"]
            if request.usage_callback is not None and (prompt_tokens > 0 or completion_tokens > 0):
                usage_payload: Dict[str, Any] = {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                }
                if usage_state["cache_read_input_tokens"] > 0:
                    usage_payload["prompt_tokens_details"] = {
                        "cached_tokens": usage_state["cache_read_input_tokens"],
                    }
                request.usage_callback(usage_payload)
            if pending_tool_calls:
                stream_complete = True
                yield "".join(
                    format_tool_call_bridge(name, args, call_id)
                    for call_id, name, args in pending_tool_calls
                )
            if output_limited:
                raise ProviderOutputLimitError(
                    "Anthropic output stopped because the configured token limit was reached"
                )
            if not stream_complete:
                raise ProviderProtocolError(
                    "Anthropic stream ended before a completion marker"
                )
        except socket.timeout as exc:
            raise ProviderTimeoutError(f"Anthropic request timed out after {request.timeout_seconds}s") from exc
        except urllib.error.HTTPError as e:
            handle_http_error(e, url)
        except urllib.error.URLError as e:
            if isinstance(e.reason, socket.timeout):
                raise ProviderTimeoutError(f"Anthropic request timed out after {request.timeout_seconds}s") from e
            raise ProviderConnectionError(f"Could not connect to endpoint at {url}: {e}") from e

    def list_models(
        self, base_url: Optional[str] = None, api_key: Optional[str] = None, timeout: float = 5.0
    ) -> ModelDiscoveryResult:
        base = (base_url or DEFAULT_ANTHROPIC_URL).rstrip("/")
        url = f"{base}/v1/models"
        headers = {
            "User-Agent": "Kitt-Agent-CLI",
            "anthropic-version": "2023-06-01",
        }
        if api_key:
            headers["x-api-key"] = api_key

        req = urllib.request.Request(url, headers=headers)
        try:
            with secure_urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                raw_data = data.get("data", []) if isinstance(data, dict) else data
                models: List[ModelDescriptor] = []
                if isinstance(raw_data, list):
                    for item in raw_data:
                        if isinstance(item, dict) and (item.get("id") or item.get("name")):
                            mid = item.get("id") or item.get("name")
                            models.append(
                                ModelDescriptor(
                                    provider_id="anthropic",
                                    id=mid,
                                    name=mid,
                                    raw_metadata=item,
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
