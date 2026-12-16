"""Ollama protocol runtime adapter.

Native tool calling, structured output (JSON Schema via ``format``),
family sampling, thinking control and real model discovery via
``/api/show``. Text-envelope fallback stays available for models without
tool support: the loop only sees the internal ``<kitt-tool>`` bridge.
"""
from __future__ import annotations

import hashlib
import json
import re
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Iterator, List, Optional

from kitt_protocol import MAX_TOOL_ARGUMENT_BYTES

from kitt.domain.providers import (
    ModelDescriptor,
    ModelDiscoveryResult,
    ProviderDiscoveryStatus,
    ProviderHealth,
    ProviderOutputLimitError,
    ProviderProtocolError,
    ProviderRecoverableError,
    ProviderTimeoutError,
    ProviderConnectionError,
    ProviderContextOverflowError,
)
from kitt.adapters.providers.http_security import secure_urlopen, sanitize_remote_text
from kitt.adapters.providers.backends.base import handle_http_error, is_context_overflow_message
from kitt.domain.providers import LLMRequest, ShellResponse
from kitt.domain.tool_protocol import MAX_PACKED_ACTIONS, format_tool_call_bridge

DEFAULT_OLLAMA_URL = "http://localhost:11434"

LFM_CHAT_TEMPLATE = """{{ if .System }}<|startoftext|><|im_start|>system
{{ .System }}<|im_end|>
{{ end }}<|im_start|>user
{{ .Prompt }}<|im_end|>
<|im_start|>assistant
"""


def _base(base_url: Optional[str]) -> str:
    base = (base_url or DEFAULT_OLLAMA_URL).strip().rstrip("/")
    if base and not base.startswith(("http://", "https://")):
        base = f"http://{base}"
    return base


def parse_ollama_show(name: str, show: Any, tag: Optional[Dict[str, Any]] = None) -> ModelDescriptor:
    """Build a descriptor from /api/show (+ /api/tags entry when present).

    Pure and defensive: any missing/garbled field falls back to defaults
    instead of failing discovery.
    """
    show = show if isinstance(show, dict) else {}
    tag = tag if isinstance(tag, dict) else {}
    details = show.get("details") if isinstance(show.get("details"), dict) else {}
    if not details and isinstance(tag.get("details"), dict):
        details = tag["details"]
    model_info = show.get("model_info") if isinstance(show.get("model_info"), dict) else {}
    capabilities = show.get("capabilities")
    caps = tuple(
        str(c).strip().lower() for c in capabilities if isinstance(c, str) and c.strip()
    ) if isinstance(capabilities, list) else ()

    context_window: Optional[int] = None
    for key, value in model_info.items():
        if str(key).endswith(".context_length") and isinstance(value, int) and value > 0:
            context_window = value
            break
    if context_window is None:
        parameters = str(show.get("parameters") or "")
        match = re.search(r"(?m)^num_ctx\s+(\d+)\s*$", parameters)
        if match:
            context_window = int(match.group(1))

    return ModelDescriptor(
        provider_id="ollama",
        id=name,
        name=name,
        context_window=context_window,
        supports_tools="tools" in caps,
        supports_reasoning="thinking" in caps,
        supports_thinking="thinking" in caps,
        supports_json=True,  # /api/chat format=json|schema is protocol-level
        family=(details.get("family") or None),
        quantization=(details.get("quantization_level") or None),
        capabilities=caps,
        raw_metadata={"tag": tag, "details": details, "capabilities": list(caps)},
    )


def _bridge_from_tool_calls(tool_calls: Any, allowed_names: set) -> str:
    """Validate Ollama message.tool_calls and render the internal bridge.

    Up to ``MAX_PACKED_ACTIONS`` calls bridge as concatenated envelopes
    in emission order; the loop executes a pack only when every call is
    independent read-only. More than that is recoverable, never a
    silent truncation to the first calls.
    """
    if not isinstance(tool_calls, list) or not tool_calls:
        raise ProviderProtocolError("Ollama returned an invalid tool call")
    if len(tool_calls) > MAX_PACKED_ACTIONS:
        raise ProviderRecoverableError(
            f"More than {MAX_PACKED_ACTIONS} native tool calls were "
            "rejected; no host action was executed. Group at most "
            f"{MAX_PACKED_ACTIONS} independent read-only calls, and send "
            "mutations alone.",
            code="native_tool_call_invalid",
        )
    bridges = []
    for index, part in enumerate(tool_calls):
        function = part.get("function") if isinstance(part, dict) else None
        if not isinstance(function, dict):
            raise ProviderProtocolError("Ollama returned an invalid tool function")
        name = function.get("name", "")
        if not isinstance(name, str) or name not in allowed_names:
            raise ProviderProtocolError("Ollama returned a tool outside the request allowlist")
        raw_args = function.get("arguments", {})
        if isinstance(raw_args, str):
            if len(raw_args.encode("utf-8")) > MAX_TOOL_ARGUMENT_BYTES:
                raise ProviderProtocolError("Ollama tool call exceeds protocol limits")
            try:
                arguments = json.loads(raw_args) if raw_args.strip() else {}
            except (ValueError, RecursionError) as exc:
                raise ProviderProtocolError("Ollama returned invalid tool arguments") from exc
        elif isinstance(raw_args, dict):
            arguments = raw_args
        else:
            raise ProviderProtocolError("Ollama returned invalid tool arguments")
        if not isinstance(arguments, dict):
            raise ProviderProtocolError("Ollama returned non-object tool arguments")
        if len(json.dumps(arguments, ensure_ascii=False).encode("utf-8")) > MAX_TOOL_ARGUMENT_BYTES:
            raise ProviderProtocolError("Ollama tool call exceeds protocol limits")
        digest = hashlib.sha256(
            json.dumps({"name": name, "arguments": arguments,
                        "index": index}, sort_keys=True).encode()
        ).hexdigest()[:12]
        bridges.append(format_tool_call_bridge(
            name, arguments, f"call_ollama_{digest}"))
    return "".join(bridges)


class OllamaAdapter:
    """Adapter for Ollama local daemon (/api/chat, /api/tags, /api/show)."""

    def stream(self, request: LLMRequest) -> Iterator[str]:
        if request.wire_format == "shell" and not (
            isinstance(request.response_schema, dict) and request.response_schema
        ):
            raise ProviderProtocolError("Ollama does not expose the required shell GBNF constraint")
        from kitt.adapters.providers.tool_messages import (
            normalize_ollama_tool_messages, openai_tools_from_definitions,
        )

        url = f"{_base(request.base_url)}/api/chat"
        tools = (
            openai_tools_from_definitions(request.tool_definitions)
            if request.native_tools else []
        )
        messages: List[Dict[str, Any]] = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})
        messages.extend(
            normalize_ollama_tool_messages(request.messages) if tools
            else request.messages
        )

        options: Dict[str, Any] = {
            "temperature": request.temperature,
            "num_ctx": request.context_window,
            "num_predict": request.max_output_tokens,
        }
        for key in ("top_p", "repeat_penalty", "seed", "stop"):
            if key in (request.sampling or {}):
                options[key] = request.sampling[key]
        payload: Dict[str, Any] = {
            "model": request.model,
            "messages": messages,
            "stream": True,
            "options": options,
        }
        if tools:
            payload["tools"] = tools
        if isinstance(request.response_schema, dict) and request.response_schema:
            payload["format"] = request.response_schema
        elif request.response_format == "json":
            payload["format"] = "json"
        if request.think is not None:
            payload["think"] = bool(request.think)
        if "lfm" in request.model.lower():
            payload["template"] = LFM_CHAT_TEMPLATE
        if request.keep_alive:
            payload["keep_alive"] = request.keep_alive

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )

        allowed_names = {tool["function"]["name"] for tool in tools}
        in_thinking = False
        pending_tool_calls: Any = None
        # Structured-action responses are one constrained JSON object;
        # buffer it and convert to the internal bridge at the end
        # instead of streaming raw envelope fragments to the loop.
        structured_parts: List[str] = []
        structured_bytes = 0
        try:
            with secure_urlopen(req, timeout=request.timeout_seconds) as resp:
                for line in resp:
                    if not line:
                        continue
                    data = json.loads(line.decode("utf-8"))
                    if isinstance(data, dict) and data.get("error"):
                        err_msg = sanitize_remote_text(data.get("error"))
                        if is_context_overflow_message(err_msg):
                            raise ProviderContextOverflowError(f"Provider context overflow ({err_msg})")
                        raise ProviderProtocolError(f"Ollama error: {err_msg}")
                    msg = data.get("message", {}) if isinstance(data.get("message"), dict) else {}
                    if msg.get("tool_calls"):
                        pending_tool_calls = msg["tool_calls"]
                    content = msg.get("content", "") or data.get("response", "")
                    thinking = msg.get("thinking", "")
                    if thinking:
                        if not in_thinking:
                            in_thinking = True
                            yield "<think>"
                        yield thinking
                    else:
                        if in_thinking:
                            in_thinking = False
                            yield "</think>\n"
                        if content and request.structured_action:
                            if request.wire_format == "shell":
                                from kitt.domain.shell_facade import SPEC

                                structured_bytes += len(content.encode("utf-8"))
                                if structured_bytes > SPEC.max_input_bytes:
                                    raise ProviderProtocolError("Shell response exceeds the byte limit")
                            structured_parts.append(content)
                        elif content:
                            yield content
                    if data.get("done"):
                        if request.usage_callback is not None:
                            request.usage_callback({
                                "prompt_tokens": data.get("prompt_eval_count"),
                                "completion_tokens": data.get("eval_count"),
                            })
                        if str(data.get("done_reason") or "").lower() == "length":
                            raise ProviderOutputLimitError(
                                "Ollama output stopped because the configured "
                                "token limit was reached"
                            )
                if in_thinking:
                    yield "</think>\n"
                if pending_tool_calls:
                    yield _bridge_from_tool_calls(pending_tool_calls, allowed_names)
                elif request.structured_action:
                    if request.wire_format == "shell":
                        yield ShellResponse("".join(structured_parts))
                    else:
                        from kitt.adapters.providers.constrained import (
                            bridge_from_action_envelope,
                        )

                        yield bridge_from_action_envelope("".join(structured_parts))
        except socket.timeout as exc:
            raise ProviderTimeoutError(f"Ollama request timed out after {request.timeout_seconds}s") from exc
        except urllib.error.HTTPError as e:
            handle_http_error(e, url)
        except urllib.error.URLError as e:
            if isinstance(e.reason, socket.timeout):
                raise ProviderTimeoutError(f"Ollama request timed out after {request.timeout_seconds}s") from e
            raise ProviderConnectionError(f"Could not connect to Ollama at {url}: {e}") from e

    def _show(self, base: str, name: str, timeout: float) -> Optional[Dict[str, Any]]:
        req = urllib.request.Request(
            f"{base}/api/show",
            data=json.dumps({"model": name}).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "Kitt-Agent-CLI"},
        )
        try:
            with secure_urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None  # discovery degrades to tag defaults, never fails

    def list_models(
        self, base_url: Optional[str] = None, api_key: Optional[str] = None, timeout: float = 5.0
    ) -> ModelDiscoveryResult:
        base = _base(base_url)
        url = f"{base}/api/tags"
        req = urllib.request.Request(url, headers={"User-Agent": "Kitt-Agent-CLI"})

        try:
            with secure_urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                models_raw = data.get("models", [])
                models: List[ModelDescriptor] = []
                for m in models_raw[:64]:
                    if isinstance(m, dict) and m.get("name"):
                        m_name = m["name"]
                        show = self._show(base, m_name, timeout)
                        models.append(parse_ollama_show(m_name, show, m))
                if not models:
                    return ModelDiscoveryResult(status=ProviderDiscoveryStatus.NO_MODELS, models=[])
                return ModelDiscoveryResult(status=ProviderDiscoveryStatus.SUCCESS, models=models)
        except socket.timeout:
            return ModelDiscoveryResult(status=ProviderDiscoveryStatus.TIMEOUT, message="Request timed out")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                return ModelDiscoveryResult(status=ProviderDiscoveryStatus.AUTH_INVALID, message=str(e))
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
            status="unreachable",
            latency_ms=lat,
            authenticated=False,
            models_available=0,
            error_code=res.status.value,
        )
