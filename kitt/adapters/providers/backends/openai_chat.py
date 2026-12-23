"""OpenAI Chat Completions protocol runtime adapter."""
from __future__ import annotations

from kitt.domain.entities import DEFAULT_CONTEXT_WINDOW

import ipaddress
import json
import math
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, Iterator, List, Optional, Tuple

from kitt.domain.providers import (
    FinalResponse,
    ShellResponse,
    ModelDescriptor,
    ModelDiscoveryResult,
    ProviderDiscoveryStatus,
    ProviderHealth,
    ProviderTimeoutError,
    ProviderConnectionError,
    ProviderProtocolError,
    ProviderOutputLimitError,
    ProviderRecoverableError,
    ProviderContextOverflowError,
)
from kitt.adapters.providers.http_security import read_error_body, secure_urlopen, sanitize_remote_text
from kitt.adapters.providers.backends.base import handle_http_error, is_context_overflow_message
from kitt.domain.providers import LLMRequest
from kitt_protocol import MAX_TOOL_ARGUMENT_BYTES
from kitt.domain.tool_protocol import MAX_PACKED_ACTIONS, format_tool_call_bridge

DEFAULT_OPENAI_URL = "https://api.openai.com"
_COMPAT_OPTIONAL_400_HINTS = (
    "stream_options",
    "parallel_tool_calls",
    "extra_forbidden",
    "unrecognized",
    "unknown field",
    "unknown parameter",
    "unsupported",
)
_DISCOVERED_MODELS_LOCK = threading.Lock()
_DISCOVERED_MODELS_CACHE: Dict[Tuple[str, str], ModelDescriptor] = {}


def _positive_int(value: object) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def extract_openai_model_capabilities(item: dict) -> Tuple[Optional[int], int, bool, bool]:
    """Extract context_window, max_output_tokens, supports_tools, supports_reasoning from /v1/models item."""
    meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
    limit = item.get("limit") if isinstance(item.get("limit"), dict) else {}

    if item.get("owned_by") == "kitt-inference":
        # KITT advertises aliases during loading and meta.n_ctx may describe
        # the whole configured engine. The top-level loaded context is per slot.
        context_window = _positive_int(item.get("context_window")) if item.get("loaded") is True else None
    else:
        context_window = DEFAULT_CONTEXT_WINDOW
        for candidate in (
            meta.get("n_ctx"),
            item.get("n_ctx"),
            item.get("context_window"),
            item.get("context_length"),
            item.get("max_model_len"),
            item.get("max_context_length"),
            limit.get("context"),
        ):
            parsed = _positive_int(candidate)
            if parsed is not None:
                context_window = parsed
                break

    max_output_tokens = None
    for candidate in (
        meta.get("max_output_tokens"),
        item.get("max_output_tokens"),
        item.get("max_completion_tokens"),
        limit.get("output"),
    ):
        parsed = _positive_int(candidate)
        if parsed is not None:
            max_output_tokens = parsed
            break
    if max_output_tokens is None:
        max_output_tokens = (
            min(16384, max(8192, context_window // 4))
            if context_window is not None and context_window >= 16384
            else 4096
        )

    supports_tools = True
    for candidate in (
        item.get("supports_tools"),
        item.get("tool_call"),
        item.get("tools"),
        meta.get("supports_tools"),
        meta.get("tool_call"),
        meta.get("tools"),
    ):
        if isinstance(candidate, bool):
            supports_tools = candidate
            break

    supports_reasoning = bool(
        meta.get("reasoning_effort")
        or item.get("reasoning_effort")
        or item.get("supports_reasoning")
        or item.get("reasoning")
    )
    return context_window, max_output_tokens, supports_tools, supports_reasoning


def resolve_openai_profile_defaults(
    *,
    protocol: Optional[str],
    base_url: Optional[str],
    model_id: str,
    role: str,
    current_context_window: int,
    current_max_output_tokens: int,
    current_timeout_seconds: int,
    api_key: Optional[str] = None,
    is_local: bool = False,
) -> dict:
    """Resolve context window, output budget, capabilities and timeout for OpenAI-compatible profiles."""
    proto = (protocol or "").strip().lower()
    if proto not in {"openai-chat-completions", "openai-compatible", "llamacpp", "rustingstrata"}:
        return {}

    discovered: Optional[ModelDescriptor] = None
    if base_url and model_id:
        cache_key = (openai_models_url(base_url, DEFAULT_OPENAI_URL), model_id)
        with _DISCOVERED_MODELS_LOCK:
            discovered = _DISCOVERED_MODELS_CACHE.get(cache_key)
        if discovered is None:
            res = None
            try:
                res = OpenAIChatAdapter().list_models(
                    base_url=base_url,
                    api_key=api_key or None,
                    timeout=0.5,
                )
                if res.status == ProviderDiscoveryStatus.SUCCESS:
                    for item in res.models:
                        if item.id == model_id:
                            discovered = item
                            break
            except Exception:
                discovered = None
            if proto == "rustingstrata":
                # Same constraint as llamacpp below: /props facts via
                # local_server, no subclass import. Only the loaded
                # model (alias, else first listed) owns the /props
                # window; schema/grammar are server properties.
                from dataclasses import replace as _replace

                from kitt.adapters.providers.backends.local_server import (
                    descriptor_from_props,
                    probe_llamacpp,
                )

                props = probe_llamacpp(base_url, api_key, timeout=0.5,
                                       force=True)
                if discovered is not None:
                    _loaded_id = (
                        props.model_id if props is not None else None
                    ) or (
                        res.models[0].id
                        if res is not None and res.models else None)
                    loaded = (
                        discovered.id == _loaded_id
                        if _loaded_id else True)
                    discovered = _replace(
                        discovered,
                        context_window=(
                            props.context_window
                            if loaded and props is not None
                            and props.context_window
                            else discovered.context_window),
                        supports_json=True,
                        supports_grammar=True,
                        quantization=(
                            props.quantization
                            if loaded and props is not None
                            and props.quantization
                            else discovered.quantization),
                    )
                elif props is not None:
                    discovered = _replace(
                        descriptor_from_props(
                            props, provider_id="rustingstrata"),
                        supports_json=True, supports_grammar=True)
            if proto == "llamacpp":
                # Native /props facts without importing the subclass
                # adapter here (that would cycle the import graph).
                from kitt.adapters.providers.backends.local_server import (
                    descriptor_from_props,
                    enrich_descriptor_with_props,
                    probe_llamacpp,
                )

                props = probe_llamacpp(base_url, api_key, timeout=0.5)
                if props is not None:
                    discovered = (
                        enrich_descriptor_with_props(discovered, props)
                        if discovered is not None
                        else descriptor_from_props(props, model_id=model_id)
                    )

    context_window = current_context_window or DEFAULT_CONTEXT_WINDOW
    if discovered and discovered.context_window and discovered.context_window > 0:
        context_window = discovered.context_window

    floor = 8192 if role in {"principal", "execute"} else 4096
    max_output = max(int(current_max_output_tokens or 0), floor)
    if discovered and discovered.max_output_tokens and discovered.max_output_tokens > 0:
        max_output = max(max_output, discovered.max_output_tokens)
    if context_window > 0:
        max_output = min(max_output, max(1024, context_window // 2))

    supports_tools = discovered.supports_tools if discovered is not None else True
    timeout = int(current_timeout_seconds or 300)
    if is_local:
        timeout = max(timeout, 600)

    return {
        "context_window": context_window,
        "max_output_tokens": max_output,
        "supports_tools": supports_tools,
        "supports_json": True,
        "supports_grammar": bool(
            discovered is not None and discovered.supports_grammar),
        "discovered_context_window": (
            discovered.context_window if discovered is not None else None),
        "supports_thinking": bool(
            discovered is not None and discovered.supports_thinking),
        "quantization": (
            discovered.quantization if discovered is not None else None),
        "request_timeout_seconds": timeout,
    }


def normalize_openai_base_url(base_url: Optional[str], default: str = DEFAULT_OPENAI_URL) -> str:
    base = (base_url or default).strip().rstrip("/")
    if base and not base.startswith(("http://", "https://")):
        base = f"http://{base}"
    return base


def openai_chat_completions_url(base_url: Optional[str], default: str = DEFAULT_OPENAI_URL) -> str:
    base = normalize_openai_base_url(base_url, default)
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1") or base.endswith("/v1beta"):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


def openai_models_url(base_url: Optional[str], default: str = DEFAULT_OPENAI_URL) -> str:
    base = normalize_openai_base_url(base_url, default)
    if base.endswith("/models"):
        return base
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    if base.endswith("/v1") or base.endswith("/v1beta"):
        return f"{base}/models"
    return f"{base}/v1/models"


def _response_usage(body: dict) -> dict:
    """Only bounded numeric telemetry crosses the provider usage boundary."""
    usage = body.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    result = {key: value for key in ("prompt_tokens", "completion_tokens", "total_tokens")
              if type(value := usage.get(key)) is int and 0 <= value <= 1_000_000_000}
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and type(cached := details.get("cached_tokens")) is int and 0 <= cached <= 1_000_000_000:
        result["prompt_tokens_details"] = {"cached_tokens": cached}
    timings = body.get("timings")
    if isinstance(timings, dict):
        clean = {key: value for key in ("cache_n", "prompt_n", "prompt_ms", "predicted_n", "predicted_ms")
                 if type(value := timings.get(key)) in (int, float)
                 and 0 <= value <= 1_000_000_000_000 and math.isfinite(value)}
        result["timings"] = clean
        if ("prompt_tokens_details" not in result
                and type(cache_n := clean.get("cache_n")) is int):
            result["prompt_tokens_details"] = {"cached_tokens": cache_n}
        # Server prompt_n may be the number newly evaluated rather than
        # total input; don't substitute it for usage.prompt_tokens.
    return result


def _is_local_or_private_url(base_url: Optional[str], *, allow_lan: bool = False) -> bool:
    """Allow automatic loopback probe or a LAN route scoped by the client."""
    if not base_url:
        return False
    host = urllib.parse.urlparse(base_url).hostname
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    from kitt.domain.local_model import is_lan_ip

    return allow_lan and is_lan_ip(host)


class OpenAIChatAdapter:
    """Adapter for OpenAI Chat Completions API (/v1/chat/completions)."""

    # Sampling keys this server family accepts on the wire. The generic
    # OpenAI surface stays minimal; local-server subclasses widen it to
    # the fields their server documents (never send unaccepted fields).
    sampling_keys: Tuple[str, ...] = ("top_p", "seed")
    shell_schema_fallback_to_grammar = False

    def _open_http(self, request, *, timeout):
        return secure_urlopen(request, timeout=timeout)

    def _prepare_payload(self, request: LLMRequest, payload: dict) -> None:
        """Server-family payload adjustments (think fields, schema subset)."""
        if (request.think is None and request.reasoning_effort is None) or not _is_local_or_private_url(
                request.base_url, allow_lan=bool(request.conversation_key)):
            return
        from kitt.adapters.providers.backends.local_server import probe_llamacpp

        if probe_llamacpp(request.base_url, request.api_key) is None:
            return
        kwargs = dict(payload.get("chat_template_kwargs") or {})
        if request.think is False:
            kwargs["enable_thinking"] = False
            payload.setdefault("reasoning_effort", "none")
        elif request.reasoning_effort is not None:
            from kitt.domain.local_model import reasoning_budget_for_effort

            level, _ = reasoning_budget_for_effort(request.reasoning_effort)
            if request.think is True and level == "none":
                level = "low"
            payload["reasoning_effort"] = level
            if level == "none":
                kwargs["enable_thinking"] = False
            elif request.think is True:
                kwargs["enable_thinking"] = True
        elif request.think is not None:
            kwargs["enable_thinking"] = bool(request.think)
        if kwargs:
            payload["chat_template_kwargs"] = kwargs

    def _acquire_cache_lease(self, request: LLMRequest, payload: dict):
        """Pin server prompt-cache state for this request, or None.

        Default: llama.cpp ``cache_prompt``/pinned ``id_slot``, only
        when /props positively identifies llama.cpp. Subclasses whose
        server caches by prefix/history alone override to send nothing.
        """
        if not request.conversation_key:
            return None
        from kitt.adapters.providers.backends.local_server import (
            acquire_slot, probe_llamacpp,
        )

        props = probe_llamacpp(request.base_url, request.api_key)
        if props is None:
            return None
        payload["cache_prompt"] = True
        lease = acquire_slot(
            request.base_url, request.conversation_key, props.total_slots)
        if lease is not None:
            payload["id_slot"] = lease.slot
        return lease

    def _emit_non_stream_response(
        self,
        body: dict,
        request: LLMRequest,
        tools: list,
    ) -> Iterator[str]:
        if "error" in body:
            error = body["error"]
            message = error.get("message", "Provider failure") if isinstance(error, dict) else error
            code = error.get("code", "") if isinstance(error, dict) else ""
            if request.api_key:
                message = str(message).replace(request.api_key, "[REDACTED]")
            clean = sanitize_remote_text(message)
            if is_context_overflow_message(f"{code} {message}"):
                raise ProviderContextOverflowError("Provider context overflow (OpenAI error: " + clean + ")")
            raise ProviderProtocolError("OpenAI error: " + clean)

        choices = body.get("choices", [])
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
        finish_reason = choice.get("finish_reason") if choice is not None else None
        if request.usage_callback is not None and (usage := _response_usage(body)):
            if isinstance(finish_reason, str):
                usage["finish_reason"] = finish_reason if finish_reason in {
                    "stop", "length", "max_tokens", "tool_calls", "content_filter", "function_call"
                } else "other"
            request.usage_callback(usage)
        if choice is None:
            raise ProviderProtocolError("OpenAI response contained no choices")
        if finish_reason and str(finish_reason).lower() in {"length", "max_tokens"}:
            raise ProviderOutputLimitError(
                "OpenAI output stopped because the configured token limit was reached"
            )

        message = choice.get("message", {})
        if not isinstance(message, dict):
            raise ProviderProtocolError("OpenAI response contained an invalid message")

        emit_thinking = request.response_format != "json"
        reasoning = message.get("reasoning_content")
        if not isinstance(reasoning, str) or not reasoning:
            reasoning = message.get("reasoning")

        tool_calls = message.get("tool_calls") or []
        if tool_calls:
            if not isinstance(tool_calls, list):
                raise ProviderProtocolError("OpenAI returned an invalid tool call")
            if len(tool_calls) > MAX_PACKED_ACTIONS:
                raise ProviderRecoverableError(
                    f"More than {MAX_PACKED_ACTIONS} native tool calls were "
                    "rejected; no host action was executed. Group at most "
                    f"{MAX_PACKED_ACTIONS} independent read-only calls, and "
                    "send mutations alone.",
                    code="native_tool_call_invalid",
                )
            allowed = {tool["function"]["name"] for tool in tools}
            bridges = []
            for index, part in enumerate(tool_calls):
                if not isinstance(part, dict):
                    raise ProviderProtocolError("OpenAI returned an invalid tool call")
                raw_id = part.get("id")
                call_id = raw_id if isinstance(raw_id, str) and raw_id else f"call_{index}"
                if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", call_id):
                    raise ProviderProtocolError("OpenAI returned an invalid tool-call identity")
                function = part.get("function", {})
                if not isinstance(function, dict):
                    raise ProviderProtocolError("OpenAI returned an invalid tool function")
                name = function.get("name", "")
                raw_args = function.get("arguments", "")
                if not isinstance(name, str) or name not in allowed:
                    raise ProviderProtocolError("OpenAI returned a tool outside the request allowlist")
                if isinstance(raw_args, dict):
                    arguments = raw_args
                elif isinstance(raw_args, str):
                    if len(raw_args.encode("utf-8")) > MAX_TOOL_ARGUMENT_BYTES:
                        raise ProviderProtocolError("OpenAI tool call exceeds protocol limits")
                    try:
                        arguments = json.loads(raw_args) if raw_args.strip() else {}
                    except (ValueError, RecursionError) as exc:
                        raise ProviderProtocolError("OpenAI returned invalid tool arguments") from exc
                else:
                    raise ProviderProtocolError("OpenAI returned invalid tool arguments")
                if not isinstance(arguments, dict):
                    raise ProviderProtocolError("OpenAI returned non-object tool arguments")
                if len(json.dumps(arguments, ensure_ascii=False).encode("utf-8")) > MAX_TOOL_ARGUMENT_BYTES:
                    raise ProviderProtocolError("OpenAI tool call exceeds protocol limits")
                bridges.append(format_tool_call_bridge(name, arguments, call_id))
            if emit_thinking and isinstance(reasoning, str) and reasoning:
                yield f"<think>{reasoning}</think>"
            yield "".join(bridges)
            return

        content = message.get("content", "")
        if isinstance(content, str):
            if content and emit_thinking and isinstance(reasoning, str) and reasoning:
                yield f"<think>{reasoning}</think>"
            if request.structured_action:
                if request.wire_format == "shell":
                    from kitt.domain.shell_facade import SPEC

                    if len(content.encode("utf-8")) > SPEC.max_input_bytes:
                        raise ProviderProtocolError("Shell response exceeds the byte limit")
                    yield ShellResponse(content)
                else:
                    from kitt.adapters.providers.constrained import (
                        bridge_from_action_envelope,
                    )

                    yield bridge_from_action_envelope(content)
            elif content:
                yield FinalResponse(content) if request.native_tools and request.tool_definitions else content

    def stream(self, request: LLMRequest) -> Iterator[str]:
        from kitt.adapters.providers.tool_messages import (
            normalize_native_tool_messages, openai_tools_from_definitions,
        )

        url = openai_chat_completions_url(request.base_url, DEFAULT_OPENAI_URL)

        formatted_messages = []
        if request.system_prompt:
            formatted_messages.append({"role": "system", "content": request.system_prompt})
        # Wire tools only when native calling was negotiated; a local
        # model without tool support must not receive a tools payload it
        # cannot honor (it gets restricted decoding or the text envelope).
        tools = (
            openai_tools_from_definitions(request.tool_definitions)
            if request.native_tools else []
        )
        formatted_messages.extend(
            normalize_native_tool_messages(
                request.messages,
                preserve_thinking=request.preserve_thinking,
            ) if tools else request.messages
        )

        payload = {
            "model": request.model,
            "messages": formatted_messages,
            "stream": True,
            "temperature": request.temperature,
        }
        if request.prompt_cache_key:
            payload["prompt_cache_key"] = request.prompt_cache_key[:64]
        if request.max_output_tokens and request.max_output_tokens > 0:
            payload["max_tokens"] = request.max_output_tokens
        if request.wire_format == "shell":
            if not request.structured_action or request.native_tools:
                raise ProviderProtocolError("Shell wire format requires a constrained non-native action request")
            if isinstance(request.response_schema, dict) and request.response_schema:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": "kitt_shell", "schema": request.response_schema},
                }
            else:
                from kitt.domain.shell_facade import shell_grammar

                payload["grammar"] = shell_grammar(required_type=(request.request_metadata or {}).get("shell_response_type"))
        elif isinstance(request.response_schema, dict) and request.response_schema:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "kitt_result", "schema": request.response_schema},
            }
        elif request.response_format == "json":
            payload["response_format"] = {"type": "json_object"}
        elif request.structured_action:
            # No JSON-schema support advertised: enforce the same action
            # envelope with a GBNF grammar (llama.cpp-style servers).
            from kitt.adapters.providers.constrained import (
                action_envelope_grammar,
            )

            payload["grammar"] = action_envelope_grammar(
                max_actions=MAX_PACKED_ACTIONS)
        for _key in self.sampling_keys:
            if _key in (request.sampling or {}):
                payload[_key] = request.sampling[_key]
        self._prepare_payload(request, payload)
        if tools:
            # Parallel calls are bounded host-side: the loop executes a pack
            # only when every call is independent read-only (max 4).
            payload.update(tools=tools, tool_choice="auto", parallel_tool_calls=True)
        # Local-server prompt-cache pinning: only when the client scoped
        # this request to a conversation AND /props positively identifies
        # a llama.cpp server. Unknown slot count -> cache_prompt only,
        # the server picks the slot. Any probe failure adds nothing.
        slot_lease = self._acquire_cache_lease(request, payload)
        if request.usage_callback is not None:
            payload["stream_options"] = {"include_usage": True}

        headers = {
            "Content-Type": "application/json",
            "User-Agent": "Kitt-Agent-CLI",
        }
        if request.api_key:
            headers["Authorization"] = f"Bearer {request.api_key}"
        headers.update(request.extra_headers)

        def _open_stream(req_payload: dict):
            req = urllib.request.Request(
                url,
                data=json.dumps(req_payload).encode("utf-8"),
                headers=headers,
            )
            return self._open_http(req, timeout=request.timeout_seconds)

        stream_complete = False
        stream_data_frames = 0
        terminal_reason = None
        usage_state: dict = {}
        request_started = time.perf_counter() if request.usage_callback is not None else 0
        first_delta_ms = None
        output_limited = False
        in_thinking = False
        emit_thinking = request.response_format != "json"
        calls: Dict[int, Dict[str, str]] = {}
        content_parts = []
        shell_content_bytes = 0
        shell_stream_bytes = 0
        try:
            try:
                resp_cm = _open_stream(payload)
            except urllib.error.HTTPError as e:
                body = read_error_body(e)
                has_optional = "stream_options" in payload or "parallel_tool_calls" in payload
                if e.code == 400 and isinstance(payload.get("response_format"), dict) and payload["response_format"].get("type") == "json_schema":
                    compat_payload = dict(payload)
                    if request.wire_format == "shell" and self.shell_schema_fallback_to_grammar:
                        from kitt.domain.shell_facade import shell_grammar

                        compat_payload.pop("response_format", None)
                        compat_payload["grammar"] = shell_grammar(required_type=(request.request_metadata or {}).get("shell_response_type"))
                    elif request.wire_format == "shell":
                        compat_payload["response_format"] = {"type": "json_object"}
                    elif request.structured_action:
                        # Degrading a constrained action to free-form
                        # json_object would silently lose the guarantee;
                        # retry with the equivalent GBNF grammar instead.
                        from kitt.adapters.providers.constrained import (
                            action_envelope_grammar,
                        )

                        compat_payload.pop("response_format", None)
                        compat_payload["grammar"] = action_envelope_grammar(
                            max_actions=MAX_PACKED_ACTIONS)
                    else:
                        compat_payload["response_format"] = {"type": "json_object"}
                    resp_cm = _open_stream(compat_payload)
                elif e.code == 400 and "grammar" in payload and request.structured_action and request.wire_format != "shell":
                    # Grammar rejected (build without GBNF, parse quirk):
                    # retry once with the equivalent JSON Schema from the
                    # same canonical envelope, subset-sanitized. Never
                    # degrade to free-form json_object (no guarantee).
                    from kitt.adapters.providers.constrained import (
                        action_envelope_schema, json_schema_subset,
                    )

                    compat_payload = dict(payload)
                    compat_payload.pop("grammar", None)
                    compat_payload["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {
                            "name": "kitt_result",
                            "schema": json_schema_subset(
                                action_envelope_schema(
                                    max_actions=MAX_PACKED_ACTIONS)),
                        },
                    }
                    resp_cm = _open_stream(compat_payload)
                elif e.code == 400 and has_optional and any(h in body.lower() for h in _COMPAT_OPTIONAL_400_HINTS):
                    compat_payload = {
                        k: v for k, v in payload.items()
                        if k not in {"stream_options", "parallel_tool_calls"}
                    }
                    resp_cm = _open_stream(compat_payload)
                else:
                    handle_http_error(e, url, body=body)
                    return

            with resp_cm as resp:
                resp_headers = getattr(resp, "headers", None)
                content_type = str(resp_headers.get("Content-Type", "") or "").lower() if resp_headers else ""
                shell_http_limit = MAX_TOOL_ARGUMENT_BYTES * 8
                shell_stream_limit = MAX_TOOL_ARGUMENT_BYTES * 64
                if "application/json" in content_type and "event-stream" not in content_type:
                    raw_bytes = resp.read(shell_http_limit + 1) if request.wire_format == "shell" else resp.read()
                    if request.wire_format == "shell" and len(raw_bytes) > shell_http_limit:
                        raise ProviderProtocolError("Shell HTTP response exceeds the byte limit")
                    raw_body = raw_bytes.decode("utf-8", "replace")
                    try:
                        parsed_body = json.loads(raw_body)
                    except json.JSONDecodeError as exc:
                        raise ProviderProtocolError("OpenAI returned invalid JSON response") from exc
                    if not isinstance(parsed_body, dict):
                        raise ProviderProtocolError("OpenAI returned a non-object JSON response")
                    yield from self._emit_non_stream_response(parsed_body, request, tools)
                    return

                lines = iter(lambda: resp.readline(shell_http_limit + 1), b"") if request.wire_format == "shell" else resp
                for line in lines:
                    if request.wire_format == "shell":
                        shell_stream_bytes += len(line)
                        if len(line) > shell_http_limit or shell_stream_bytes > shell_stream_limit:
                            raise ProviderProtocolError("Shell HTTP response exceeds the byte limit")
                    try:
                        line_str = line.decode("utf-8").strip()
                    except UnicodeDecodeError as exc:
                        raise ProviderProtocolError("OpenAI stream returned invalid UTF-8; response discarded") from exc
                    if not line_str.startswith("data:"):
                        continue
                    data_content = line_str[5:].strip()
                    if not data_content:
                        continue
                    if data_content == "[DONE]":
                        stream_complete = True
                        break
                    stream_data_frames += 1
                    try:
                        chunk = json.loads(data_content)
                    except json.JSONDecodeError as exc:
                        # Skipping a damaged delta could silently change a buffered
                        # shell/tool action even if the server later sends [DONE].
                        raise ProviderProtocolError(
                            f"OpenAI stream returned invalid SSE JSON frame {stream_data_frames}; response discarded"
                        ) from exc
                    if not isinstance(chunk, dict):
                        raise ProviderProtocolError("OpenAI stream returned a non-object event")
                    if "error" in chunk:
                        error = chunk["error"]
                        message = error.get("message", "Provider streaming failure") if isinstance(error, dict) else error
                        code = error.get("code", "") if isinstance(error, dict) else ""
                        if request.api_key:
                            message = str(message).replace(request.api_key, "[REDACTED]")
                        clean = sanitize_remote_text(message)
                        if is_context_overflow_message(f"{code} {message}"):
                            raise ProviderContextOverflowError("Provider context overflow (OpenAI streaming error: " + clean + ")")
                        raise ProviderProtocolError("OpenAI streaming error: " + clean)
                    if (request.usage_callback is not None
                            and ("usage" in chunk or "timings" in chunk)
                            and (usage := _response_usage(chunk))):
                        usage_state.update(usage)
                    choices = chunk.get("choices", [])
                    if (
                        not isinstance(choices, list)
                        or not choices
                        or not isinstance(choices[0], dict)
                    ):
                        continue
                    choice = choices[0]
                    finish_reason = choice.get("finish_reason")
                    if finish_reason:
                        stream_complete = True
                        if isinstance(finish_reason, str):
                            terminal_reason = finish_reason if finish_reason in {
                                "stop", "length", "max_tokens", "tool_calls", "content_filter", "function_call"
                            } else "other"
                        output_limited = str(finish_reason).lower() in {"length", "max_tokens"}
                    delta = choice.get("delta", {})
                    if isinstance(delta, dict):
                        if (request_started and first_delta_ms is None
                                and any(delta.get(key) for key in (
                                    "content", "reasoning_content", "reasoning", "tool_calls"
                                ))):
                            first_delta_ms = (time.perf_counter() - request_started) * 1000
                        reasoning = delta.get("reasoning_content")
                        if not isinstance(reasoning, str) or not reasoning:
                            reasoning = delta.get("reasoning")
                        if emit_thinking and isinstance(reasoning, str) and reasoning:
                            if not in_thinking:
                                yield "<think>"
                                in_thinking = True
                            yield reasoning
                        content = delta.get("content", "")
                        if isinstance(content, str) and content:
                            if in_thinking:
                                yield "</think>"
                                in_thinking = False
                            if tools or request.structured_action:
                                if request.wire_format == "shell":
                                    from kitt.domain.shell_facade import SPEC

                                    shell_content_bytes += len(content.encode("utf-8"))
                                    if shell_content_bytes > SPEC.max_input_bytes:
                                        raise ProviderProtocolError("Shell response exceeds the byte limit")
                                content_parts.append(content)
                            else:
                                yield content
                        tool_deltas = delta.get("tool_calls") or []
                        if tool_deltas and in_thinking:
                            yield "</think>"
                            in_thinking = False
                        for part in tool_deltas:
                            if not isinstance(part, dict):
                                raise ProviderProtocolError("OpenAI returned an invalid tool call")
                            index = part.get("index", 0)
                            if type(index) is not int or not 0 <= index <= 15:
                                raise ProviderProtocolError("OpenAI returned an invalid tool-call index")
                            if index not in calls and len(calls) >= MAX_PACKED_ACTIONS:
                                raise ProviderRecoverableError(
                                    f"More than {MAX_PACKED_ACTIONS} native "
                                    "tool calls were rejected; no host action "
                                    "was executed. Group at most "
                                    f"{MAX_PACKED_ACTIONS} independent "
                                    "read-only calls, and send mutations alone.",
                                    code="native_tool_call_invalid",
                                )
                            call = calls.setdefault(
                                index, {"id": "", "name": "", "arguments": ""})
                            part_id = part.get("id")
                            if isinstance(part_id, str) and part_id:
                                if call["id"] and call["id"] != part_id:
                                    raise ProviderRecoverableError(
                                        "Multiple native tool-call identities were rejected; no host action was executed. Return exactly one tool call.",
                                        code="native_tool_call_invalid",
                                    )
                                call["id"] = part_id
                                if len(call["id"]) > 128:
                                    raise ProviderProtocolError("OpenAI tool-call identity exceeds protocol limits")
                            function = part.get("function", {})
                            if not isinstance(function, dict):
                                raise ProviderProtocolError("OpenAI returned an invalid tool function")
                            for key in ("name", "arguments"):
                                value = function.get(key)
                                if isinstance(value, str):
                                    call[key] += value
                            if len(call["name"]) > 64 or len(call["arguments"].encode("utf-8")) > MAX_TOOL_ARGUMENT_BYTES:
                                raise ProviderProtocolError("OpenAI tool call exceeds protocol limits")
            if in_thinking:
                yield "</think>"
                in_thinking = False
            if usage_state and request.usage_callback is not None:
                usage_state["ttft_ms"] = first_delta_ms
                if terminal_reason is not None:
                    usage_state["finish_reason"] = terminal_reason
                request.usage_callback(usage_state)
            if output_limited:
                raise ProviderOutputLimitError(
                    "OpenAI output stopped because the configured token limit was reached"
                )
            if not stream_complete:
                raise ProviderProtocolError(
                    f"OpenAI stream ended before a completion marker after {stream_data_frames} data frames; "
                    "response discarded. Check the provider/server and LAN relay logs."
                )
            if calls:
                allowed = {tool["function"]["name"] for tool in tools}
                bridges = []
                for index in sorted(calls):
                    call = calls[index]
                    if not call["id"]:
                        call["id"] = f"call_{index}"
                    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", call["id"]):
                        raise ProviderProtocolError("OpenAI returned an invalid tool-call identity")
                    if call["name"] not in allowed:
                        raise ProviderProtocolError("OpenAI returned a tool outside the request allowlist")
                    try:
                        arguments = json.loads(call["arguments"]) if call["arguments"].strip() else {}
                    except (ValueError, RecursionError) as exc:
                        raise ProviderProtocolError("OpenAI returned invalid tool arguments") from exc
                    if not isinstance(arguments, dict):
                        raise ProviderProtocolError("OpenAI returned non-object tool arguments")
                    bridges.append(format_tool_call_bridge(
                        call["name"], arguments, call["id"]))
                yield "".join(bridges)
            elif request.structured_action:
                from kitt.adapters.providers.constrained import (
                    bridge_from_action_envelope,
                )

                content = "".join(content_parts)
                yield ShellResponse(content) if request.wire_format == "shell" else bridge_from_action_envelope(content)
            elif tools and content_parts:
                yield FinalResponse("".join(content_parts))
        except TimeoutError as exc:
            raise ProviderTimeoutError(f"OpenAI request timed out after {request.timeout_seconds}s") from exc
        except urllib.error.HTTPError as e:
            handle_http_error(e, url)
        except urllib.error.URLError as e:
            if isinstance(e.reason, socket.timeout):
                raise ProviderTimeoutError(f"OpenAI request timed out after {request.timeout_seconds}s") from e
            raise ProviderConnectionError(f"Could not connect to endpoint at {url}: {e}") from e
        finally:
            if slot_lease is not None:
                # Release keeps the slot reserved for this conversation
                # (tool execution / pending approval) before it becomes
                # evictable under pressure from other conversations.
                slot_lease.release()

    def list_models(
        self, base_url: Optional[str] = None, api_key: Optional[str] = None, timeout: float = 5.0
    ) -> ModelDiscoveryResult:
        url = openai_models_url(base_url, DEFAULT_OPENAI_URL)
        headers = {"User-Agent": "Kitt-Agent-CLI"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        req = urllib.request.Request(url, headers=headers)
        try:
            with self._open_http(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                raw_data = data.get("data", []) if isinstance(data, dict) else data
                models: List[ModelDescriptor] = []
                if isinstance(raw_data, list):
                    for item in raw_data:
                        if isinstance(item, dict) and (item.get("id") or item.get("name")):
                            mid = item.get("id") or item.get("name")
                            ctx, max_out, supports_tools, supports_reasoning = extract_openai_model_capabilities(item)
                            descriptor = ModelDescriptor(
                                provider_id="openai",
                                id=mid,
                                name=mid,
                                context_window=ctx,
                                max_output_tokens=max_out,
                                supports_tools=supports_tools,
                                supports_reasoning=supports_reasoning,
                                supports_thinking=supports_reasoning,
                                raw_metadata=item,
                            )
                            models.append(descriptor)
                            with _DISCOVERED_MODELS_LOCK:
                                _DISCOVERED_MODELS_CACHE[(url, mid)] = descriptor
                if not models:
                    return ModelDiscoveryResult(status=ProviderDiscoveryStatus.NO_MODELS, models=[])
                return ModelDiscoveryResult(status=ProviderDiscoveryStatus.SUCCESS, models=models)
        except TimeoutError:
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
