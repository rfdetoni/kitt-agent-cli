"""Official ChatGPT plan Responses transport, including host-owned function calls."""
import json
import re
import time
import urllib.error
from urllib.request import Request

from kitt.llm.chatgpt_plan_auth import access_token, RESOURCE
from kitt.llm.domain import (
    ModelDescriptor, ModelDiscoveryResult, ProviderAuthError, ProviderCapabilityError,
    ProviderDiscoveryStatus, ProviderHealth, ProviderProtocolError, ProviderRateLimitError,
)
from kitt.llm.http_security import secure_urlopen
from kitt.llm.providers.kitt_reverse_proxy import normalize_native_tool_messages, openai_tools_from_definitions
from kitt_protocol import MAX_TOOL_ARGUMENT_BYTES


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


_CALL_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_NAMESPACE = "kitt_host"


def _inputs(messages, tools):
    inputs = []
    pending = set()
    source = normalize_native_tool_messages(messages) if tools else messages
    for item in source:
        if not isinstance(item, dict):
            raise ProviderCapabilityError("Unsupported ChatGPT plan message")
        role = item.get("role")
        content = item.get("content")
        if role == "tool" and tools:
            call_id = item.get("tool_call_id")
            if not isinstance(call_id, str) or call_id not in pending or not isinstance(content, str):
                raise ProviderCapabilityError("Unmatched ChatGPT plan tool result")
            pending.remove(call_id)
            inputs.append({"type": "function_call_output", "call_id": call_id, "output": content})
            continue
        if role not in {"system", "developer", "user", "assistant"}:
            raise ProviderCapabilityError("Unsupported ChatGPT plan role")
        calls = item.get("tool_calls")
        if calls:
            if not tools or role != "assistant" or not isinstance(calls, list) or len(calls) != 1:
                raise ProviderCapabilityError("Unsupported ChatGPT plan tool history")
            call = calls[0]
            function = call.get("function", {}) if isinstance(call, dict) else {}
            call_id = call.get("id") if isinstance(call, dict) else None
            name, arguments = function.get("name"), function.get("arguments")
            if (not isinstance(call_id, str) or not _CALL_ID.fullmatch(call_id)
                    or call_id in pending or not isinstance(name, str) or not _NAME.fullmatch(name)
                    or not isinstance(arguments, str) or len(arguments.encode()) > MAX_TOOL_ARGUMENT_BYTES):
                raise ProviderCapabilityError("Invalid ChatGPT plan tool history")
            try:
                parsed = json.loads(arguments)
            except ValueError:
                raise ProviderCapabilityError("Invalid ChatGPT plan historical arguments") from None
            if not isinstance(parsed, dict):
                raise ProviderCapabilityError("Invalid ChatGPT plan historical arguments")
            if isinstance(content, str) and content:
                inputs.append({"role": "assistant", "content": content})
            inputs.append({"type": "function_call", "call_id": call_id, "name": name,
                           "namespace": _NAMESPACE, "arguments": arguments})
            pending.add(call_id)
            continue
        if not isinstance(content, str):
            raise ProviderCapabilityError("Unsupported ChatGPT plan message")
        inputs.append({"role": "developer" if role == "system" else role, "content": content})
    if pending:
        raise ProviderCapabilityError("Incomplete ChatGPT plan tool history")
    return inputs


def _bridge(output, allowed):
    if not isinstance(output, list):
        raise ProviderProtocolError("Invalid ChatGPT plan output")
    calls = []
    for item in output:
        if not isinstance(item, dict):
            raise ProviderProtocolError("Invalid ChatGPT plan output item")
        if item.get("type") == "function_call":
            calls.append(item)
        elif item.get("type") not in {"message", "reasoning"}:
            raise ProviderProtocolError("Unexpected ChatGPT plan output action")
    if not calls:
        return None
    if len(calls) != 1:
        raise ProviderProtocolError("Multiple ChatGPT plan tool calls rejected")
    call = calls[0]
    name, call_id, arguments = call.get("name"), call.get("call_id"), call.get("arguments")
    if (call.get("namespace") != _NAMESPACE or call.get("status") not in (None, "completed")
            or not isinstance(name, str) or name not in allowed
            or not isinstance(call_id, str) or not _CALL_ID.fullmatch(call_id)
            or not isinstance(arguments, str) or len(arguments.encode()) > MAX_TOOL_ARGUMENT_BYTES):
        raise ProviderProtocolError("Unapproved or invalid ChatGPT plan tool call")
    try:
        args = json.loads(arguments)
    except ValueError:
        raise ProviderProtocolError("Invalid ChatGPT plan tool arguments") from None
    if not isinstance(args, dict):
        raise ProviderProtocolError("Invalid ChatGPT plan tool arguments")
    return "<kitt-tool>" + json.dumps({"id": call_id, "name": name, "arguments": args},
                                    ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e") + "</kitt-tool>"


class ChatGPTPlanAdapter:
    def stream(self, request):
        _check(request.base_url, request.api_key)
        if request.response_format or request.context_envelope:
            raise ProviderCapabilityError("ChatGPT plan preview does not support this structured request")
        definitions = openai_tools_from_definitions(request.tool_definitions)
        tools = []
        for entry in definitions:
            fn = entry["function"]
            if not _NAME.fullmatch(fn["name"]):
                raise ProviderCapabilityError("Tool name is not supported by Responses API")
            tools.append({"type": "function", **fn, "strict": False})
        if request.tool_definitions and not tools:
            raise ProviderCapabilityError("No valid ChatGPT plan tools")
        inputs = _inputs(request.messages, tools)
        payload = {"model": request.model, "input": inputs, "store": False, "stream": True}
        if tools:
            payload["tools"] = [{"type": "namespace", "name": _NAMESPACE,
                                  "description": "Host-owned KITT tools", "tools": tools}]
            payload["parallel_tool_calls"] = False
        buffered = []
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
                        if tools:
                            buffered.append(event["delta"])
                        else:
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
                        bridge = _bridge(result.get("output", []), {tool["name"] for tool in tools})
                        if bridge:
                            yield bridge
                        elif tools and buffered:
                            yield "".join(buffered)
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
                       name=row.get("display_name") or row["slug"], supports_tools=True,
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
