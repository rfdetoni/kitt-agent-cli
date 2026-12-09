"""OpenAI Responses protocol runtime adapter."""
from __future__ import annotations

import errno
import http.client
import json
import ssl
import re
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
    ProviderTransientTransportError,
    ProviderProtocolError,
    ProviderOutputLimitError,
    ProviderRecoverableError,
)
from kitt.llm.http_security import secure_urlopen
from kitt.llm.providers.base import LLMRequest, handle_http_error

from kitt_protocol import MAX_TOOL_ARGUMENT_BYTES

DEFAULT_OPENAI_URL = "https://api.openai.com"

_TRANSIENT_ERRNOS = {errno.ECONNABORTED, errno.ECONNRESET, errno.EPIPE,
                     errno.ECONNREFUSED, errno.ENETUNREACH, errno.EHOSTUNREACH,
                     errno.ETIMEDOUT}


def _transport_error(exc):
    """Do not classify TLS verification, policy, or arbitrary OS errors as retryable."""
    if isinstance(exc, ssl.SSLError):
        return ProviderConnectionError("OpenAI Responses TLS connection failed (" + type(exc).__name__ + ")")
    if isinstance(exc, (http.client.IncompleteRead, http.client.RemoteDisconnected)) or (
        isinstance(exc, OSError) and exc.errno in _TRANSIENT_ERRNOS
    ):
        return ProviderTransientTransportError(
            f"OpenAI Responses connection interrupted ({type(exc).__name__}, errno={getattr(exc, 'errno', None)})."
        )
    if isinstance(exc, socket.gaierror) and exc.errno == socket.EAI_AGAIN:
        return ProviderTransientTransportError("OpenAI Responses temporary DNS failure.")
    return ProviderConnectionError("OpenAI Responses transport failed (" + type(exc).__name__ + ").")


def _invalid_call(reason: str):
    return ProviderRecoverableError(
        reason + " No host action was executed. Use one declared native function call.",
        code="native_tool_call_invalid",
    )


def _responses_input(messages, tools, plan):
    """Convert completed KITT call/receipt pairs to stateless Responses items."""
    from kitt.llm.providers.kitt_reverse_proxy import normalize_native_tool_messages
    normalized = normalize_native_tool_messages(messages) if tools else messages
    result = []
    pending = None
    for message in normalized:
        role = message.get("role", "user")
        if pending is not None and (role != "tool" or message.get("tool_call_id") != pending):
            # A truncated/compacted history cannot contain an orphan call.
            result.pop()
            pending = None
        if role == "tool":
            if pending is not None and message.get("tool_call_id") == pending:
                result.append({"type": "function_call_output", "call_id": pending,
                               "output": str(message.get("content") or "")})
                pending = None
            continue
        calls = message.get("tool_calls")
        if role == "assistant" and calls:
            if len(calls) != 1:
                raise _invalid_call("Invalid tool history.")
            call = calls[0]
            function = call["function"]
            pending = call["id"]
            result.append({"type": "function_call", "call_id": pending,
                           "name": function["name"], "arguments": function["arguments"]})
            continue
        content = message.get("content")
        if content is not None:
            result.append({"role": "developer" if plan and role == "system" else role,
                           "content": content})
    if pending is not None:
        result.pop()
    return result


def _native_call(item, names):
    call_id = item.get("call_id")
    name = item.get("name")
    raw = item.get("arguments")
    if (not isinstance(call_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", call_id)
            or name not in names or not isinstance(raw, str)
            or len(raw.encode("utf-8")) > MAX_TOOL_ARGUMENT_BYTES):
        raise _invalid_call("Invalid or unauthorized function call.")
    try:
        args = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise _invalid_call("Invalid function arguments.") from exc
    if not isinstance(args, dict):
        raise _invalid_call("Function arguments must be an object.")
    return "<kitt-tool>" + json.dumps(
        {"id": call_id, "name": name, "arguments": args}, ensure_ascii=False
    ).replace("<", "\\u003c").replace(">", "\\u003e") + "</kitt-tool>"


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
        from kitt.llm.providers.kitt_reverse_proxy import openai_tools_from_definitions
        tools = [{"type": "function", **tool["function"], "strict": False}
                 for tool in openai_tools_from_definitions(request.tool_definitions)]
        names = {tool["name"] for tool in tools}
        formatted_messages.extend(_responses_input(request.messages, tools, self.chatgpt_plan))

        payload = {
            "model": request.model,
            "input": formatted_messages,
            "stream": True,
            "store": False,
        }
        if tools:
            payload.update(tools=tools, tool_choice="auto", parallel_tool_calls=False)
        # ChatGPT-plan admission rejects max_output_tokens and temperature.
        # Preserve conventional API controls outside this explicit mode.
        if not self.chatgpt_plan:
            payload["max_output_tokens"] = request.max_output_tokens
            if request.temperature != 0:
                payload["temperature"] = request.temperature

        headers = {"Content-Type": "application/json", "Accept": "text/event-stream", "Connection": "close"}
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
        text_parts = []
        text_size = 0
        calls = []
        started_call = False
        completed_output = None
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
                    if not isinstance(chunk, dict):
                        raise ProviderProtocolError("Invalid Responses event")
                    event_type = str(chunk.get("type") or "")
                    if event_type in {"response.output_item.added", "response.output_item.done"}:
                        item = chunk.get("item")
                        if isinstance(item, dict) and item.get("type") == "function_call":
                            started_call = True
                            if not tools:
                                raise _invalid_call("Unexpected function call.")
                            if event_type == "response.output_item.done":
                                calls.append(item)
                                if len(calls) > 1:
                                    raise _invalid_call("Multiple function calls rejected.")
                        continue
                    if event_type.startswith("response.function_call_arguments."):
                        started_call = True
                        continue
                    if event_type == "response.completed" or (
                        event_type == "response.done" and not self.chatgpt_plan
                    ):
                        stream_complete = True
                        response = chunk.get("response")
                        if isinstance(response, dict):
                            completed_output = response.get("output")
                            usage = response.get("usage")
                            if isinstance(usage, dict) and request.usage_callback is not None:
                                details = usage.get("input_tokens_details")
                                output_details = usage.get("output_tokens_details")
                                pairs = {
                                    "prompt_tokens": usage.get("input_tokens"),
                                    "completion_tokens": usage.get("output_tokens"),
                                    "total_tokens": usage.get("total_tokens"),
                                    "cached_tokens": details.get("cached_tokens") if isinstance(details, dict) else None,
                                    "reasoning_tokens": output_details.get("reasoning_tokens") if isinstance(output_details, dict) else None,
                                }
                                observed = {key: value for key, value in pairs.items() if type(value) is int and value >= 0}
                                if observed:
                                    request.usage_callback(observed)
                            details = response.get("incomplete_details")
                            reason = details.get("reason") if isinstance(details, dict) else None
                            output_limited = (
                                str(response.get("status") or "").lower() == "incomplete"
                                and str(reason or "").lower() in {"max_output_tokens", "max_tokens"}
                            )
                            if response.get("status") not in (None, "completed") and not output_limited:
                                raise ProviderProtocolError("Responses terminal status is not completed")
                        # The authoritative completion event ends this round.
                        # Do not wait for EOF or a socket shutdown after success.
                        break
                    elif event_type == "response.incomplete":
                        if self.chatgpt_plan:
                            raise ProviderProtocolError("ChatGPT plan response incomplete")
                        stream_complete = True
                        response = chunk.get("response")
                        details = response.get("incomplete_details") if isinstance(response, dict) else None
                        reason = details.get("reason") if isinstance(details, dict) else None
                        output_limited = str(reason or "").lower() in {"max_output_tokens", "max_tokens"}
                        if not output_limited:
                            raise ProviderProtocolError("Responses response incomplete")
                        break
                    elif event_type in {"response.failed", "error"}:
                        response = chunk.get("response")
                        error = response.get("error") if isinstance(response, dict) else chunk.get("error")
                        code = error.get("code") if isinstance(error, dict) else chunk.get("code")
                        safe = code if isinstance(code, str) and code.replace("_", "").isalnum() and len(code) <= 96 else event_type
                        raise ProviderProtocolError(f"OpenAI Responses stream reported {safe}")
                    if (self.chatgpt_plan or tools) and event_type != "response.output_text.delta":
                        continue
                    delta = chunk.get("output_text_delta", "")
                    if not isinstance(delta, str) or not delta:
                        raw_delta = chunk.get("delta")
                        if isinstance(raw_delta, str):
                            delta = raw_delta
                        elif isinstance(raw_delta, dict):
                            delta = raw_delta.get("text", "")
                    if isinstance(delta, str) and delta:
                        # Buffer tool-capable rounds: never leak an apparent
                        # action or dispatch before the terminal event.
                        if tools or self.chatgpt_plan:
                            text_parts.append(delta)
                            text_size += len(delta)
                            if text_size > 1024 * 1024:
                                raise ProviderProtocolError("Responses text exceeds limit")
                        else:
                            yield delta
            if output_limited:
                raise ProviderOutputLimitError(
                    "OpenAI Responses output stopped because the configured token limit was reached"
                )
            if not stream_complete:
                raise ProviderProtocolError(
                    "OpenAI Responses stream ended before a completion marker"
                )
            if isinstance(completed_output, list):
                terminal_calls = [item for item in completed_output if isinstance(item, dict)
                                  and item.get("type") == "function_call"]
                if calls and terminal_calls != calls:
                    # Compare the authoritative fields, not optional event metadata.
                    def identity(items):
                        return [(i.get("call_id"), i.get("name"), i.get("arguments")) for i in items]
                    if identity(calls) != identity(terminal_calls):
                        raise _invalid_call("Inconsistent terminal function call.")
                calls = terminal_calls
            if started_call or calls:
                if not tools or len(calls) != 1:
                    raise _invalid_call("Missing or multiple completed function calls.")
                yield _native_call(calls[0], names)
            elif tools or self.chatgpt_plan:
                text = "".join(text_parts)
                # Reject malformed protocol-like text; never parse it into actions.
                if re.search(r"(?i)(?:\bto\s*=\s*kitt_runtime\b|</?kitt-tool\b|</?kitt-python-compute\b)", text):
                    raise _invalid_call("Model emitted textual tool syntax.")
                if text:
                    yield text
        except socket.timeout as exc:
            raise ProviderTimeoutError(f"OpenAI Responses request timed out after {request.timeout_seconds}s") from exc
        except urllib.error.HTTPError as e:
            handle_http_error(e, url)
        except urllib.error.URLError as e:
            if isinstance(e.reason, socket.timeout):
                raise ProviderTimeoutError(f"OpenAI Responses request timed out after {request.timeout_seconds}s") from e
            raise _transport_error(e.reason) from e
        except (OSError, http.client.IncompleteRead) as exc:
            raise _transport_error(exc) from exc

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
