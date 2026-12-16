"""Structural tool schema and message translation shared by HTTP providers."""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple


_BRIDGE_RE = re.compile(r"<kitt-tool>\s*(\{[\s\S]*?\})\s*</kitt-tool>", re.IGNORECASE)

_SAFE_CALL_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")

_TOOL_FEEDBACK_PREFIXES = (
    "apply_patch was rejected before approval:",
    "the host tool call is invalid (",
    "the python_compute call is invalid (",
)

_REQUIRED_ARGS = {
    "read_file": ("path",),
    "kitt_runtime": ("operation",),
    "list_files": ("path",),
    "repository_map": ("mode",),
    "artifact_store": ("content",),
    "search": ("pattern",),
    "write_file": ("path", "content"),
    "apply_patch": ("patch",),
    "run_command": ("argv",),
    "python_compute": ("code",),
    "artifact_read": ("artifact_id",),
    "goal_create": ("objective",),
    "goal_add_gate": ("command",),
    "child_spawn": ("task",),
    "harness_remember": ("text",),
}


def _property_schema(name: str, hint: Any) -> Dict[str, Any]:
    if isinstance(hint, dict):
        if isinstance(hint.get("type"), str):
            return dict(hint)
        return {"type": "object", "additionalProperties": True}
    text = str(hint or "").lower()
    if "bool" in text:
        return {"type": "boolean"}
    if "int" in text or "number" in text or "token_budget" in name:
        return {"type": "integer"}
    if "json object" in text or name in {"arguments", "inputs", "scope"}:
        return {"type": "object", "additionalProperties": True}
    return {"type": "string"}


def _normalize_parameters(name: str, raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict) and raw.get("type") == "object":
        return dict(raw)
    source = raw if isinstance(raw, dict) else {}
    properties: Dict[str, Any] = {}
    required: List[str] = []
    for key, hint in source.items():
        if not isinstance(key, str) or not key:
            continue
        properties[key] = _property_schema(key, hint)
        if key in _REQUIRED_ARGS.get(name, ()):
            required.append(key)
    schema: Dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": True,
    }
    if required:
        schema["required"] = required
    return schema


def openai_tools_from_definitions(
    definitions: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Convert structural KITT tool definitions into OpenAI function tools."""
    result: List[Dict[str, Any]] = []
    seen = set()
    for entry in definitions or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", name)
            or name in seen
        ):
            continue
        seen.add(name)
        function: Dict[str, Any] = {
            "name": name,
            "parameters": _normalize_parameters(name, entry.get("args")),
        }
        description = entry.get("description")
        if isinstance(description, str) and description.strip():
            function["description"] = description.strip()[:4096]
        result.append({"type": "function", "function": function})
    return result


def _decode_bridge_calls(
    content: Any,
) -> List[Tuple[str, str, Dict[str, Any], str]]:
    """All bridge envelopes in an assistant message (1..4 for a pack).

    The whole stripped content must be envelopes; a message mixing
    prose with a bridge is not a tool call and stays plain text.
    """
    if not isinstance(content, str):
        return []
    text = content.strip()
    calls: List[Tuple[str, str, Dict[str, Any], str]] = []
    pos = 0
    for match in _BRIDGE_RE.finditer(text):
        if text[pos:match.start()].strip():
            return []
        pos = match.end()
        try:
            value = json.loads(match.group(1))
        except json.JSONDecodeError:
            return []
        if not isinstance(value, dict):
            return []
        call_id = value.get("id")
        name = value.get("name")
        arguments = value.get("arguments")
        if (
            not isinstance(call_id, str)
            or not _SAFE_CALL_ID.fullmatch(call_id)
            or not isinstance(name, str)
            or not isinstance(arguments, dict)
        ):
            return []
        summary = value.get("reasoning_summary")
        reasoning_summary = (
            " ".join(summary.split())[:400] if isinstance(summary, str) else "")
        calls.append((call_id, name, arguments, reasoning_summary))
    if not calls or text[pos:].strip():
        return []
    return calls


def _is_tool_feedback_message(content: Any) -> bool:
    """Identify KITT-generated execution/preflight feedback for a prior tool call."""
    if content is None:
        return False
    text = str(content).strip().lower()
    if "result from the host" in text[:512]:
        return True
    # Host synthetic messages carry a "[HOST — not the user]" first line.
    if text.startswith("[host"):
        text = text.split("\n", 1)[-1].lstrip()
    return any(text.startswith(prefix) for prefix in _TOOL_FEEDBACK_PREFIXES)


def normalize_native_tool_messages(
    messages: List[Dict[str, Any]], *, preserve_thinking: bool = False,
) -> List[Dict[str, Any]]:
    """Restore native assistant.tool_calls -> tool(tool_call_id) from KITT's text loop."""
    normalized: List[Dict[str, Any]] = []
    pending: List[Tuple[str, str]] = []  # (call_id, name) awaiting results
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user")
        content = message.get("content")
        if role == "assistant":
            bridged = _decode_bridge_calls(content)
            if bridged:
                normalized.append(
                    {
                        "role": "assistant",
                        "content": bridged[0][3] or None,
                        "tool_calls": [
                            {
                                "id": call_id,
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "arguments": json.dumps(
                                        arguments, ensure_ascii=False, separators=(",", ":")
                                    ),
                                },
                            }
                            for call_id, name, arguments, _summary in bridged
                        ],
                    }
                )
                pending = [(call_id, name) for call_id, name, _a, _s in bridged]
                continue
        if role == "user" and pending:
            result_text = "" if content is None else str(content)
            if _is_tool_feedback_message(result_text):
                call_id, name = pending.pop(0)
                tool_msg: Dict[str, Any] = {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": result_text,
                }
                if name:
                    tool_msg["name"] = name
                normalized.append(tool_msg)
                continue
            pending = []
        if role == "assistant" and isinstance(content, str) and not preserve_thinking:
            from kitt.domain.local_model import strip_thinking
            content = strip_thinking(content)
        clean: Dict[str, Any] = {"role": role, "content": content}
        for key in ("name", "tool_call_id", "tool_calls"):
            if key in message:
                clean[key] = message[key]
        normalized.append(clean)
    return normalized


def _valid_tool_entries(
    definitions: Optional[List[Dict[str, Any]]],
) -> List[Tuple[str, Optional[str], Dict[str, Any]]]:
    entries: List[Tuple[str, Optional[str], Dict[str, Any]]] = []
    seen = set()
    for entry in definitions or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", name)
            or name in seen
        ):
            continue
        seen.add(name)
        raw_desc = entry.get("description")
        desc = raw_desc.strip()[:4096] if isinstance(raw_desc, str) and raw_desc.strip() else None
        entries.append((name, desc, _normalize_parameters(name, entry.get("args"))))
    return entries


def anthropic_tools_from_definitions(
    definitions: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Convert KITT tool definitions into Anthropic Messages API tools."""
    tools: List[Dict[str, Any]] = []
    for name, desc, schema in _valid_tool_entries(definitions):
        tool: Dict[str, Any] = {"name": name, "input_schema": schema}
        if desc:
            tool["description"] = desc
        tools.append(tool)
    if tools:
        tools[-1]["cache_control"] = {"type": "ephemeral"}
    return tools


def _append_anthropic_message(
    normalized: List[Dict[str, Any]],
    role: str,
    content: Any,
) -> None:
    if isinstance(content, str):
        if not content:
            return
        blocks: Any = content
    else:
        blocks = list(content or ())
        if not blocks:
            return
    if not normalized or normalized[-1]["role"] != role:
        normalized.append({"role": role, "content": blocks})
        return
    prev = normalized[-1]["content"]
    prev_blocks = [{"type": "text", "text": prev}] if isinstance(prev, str) else list(prev)
    new_blocks = [{"type": "text", "text": blocks}] if isinstance(blocks, str) else blocks
    normalized[-1]["content"] = prev_blocks + new_blocks


def normalize_anthropic_messages(
    messages: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Restore Anthropic assistant tool_use / user tool_result from KITT's loop."""
    from kitt.domain.local_model import strip_thinking

    normalized: List[Dict[str, Any]] = []
    pending: List[Tuple[str, str]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        raw_role = str(message.get("role") or "user").lower()
        if raw_role == "system":
            continue
        role = "user" if raw_role in ("user", "human") else "assistant"
        content = message.get("content")
        if role == "assistant":
            bridged = _decode_bridge_calls(content)
            if bridged:
                blocks: List[Dict[str, Any]] = []
                if bridged[0][3]:
                    blocks.append({"type": "text", "text": bridged[0][3]})
                for call_id, name, arguments, _summary in bridged:
                    blocks.append({
                        "type": "tool_use",
                        "id": call_id,
                        "name": name,
                        "input": arguments,
                    })
                _append_anthropic_message(normalized, "assistant", blocks)
                pending = [(call_id, name) for call_id, name, _a, _s in bridged]
                continue
        if role == "user" and pending:
            result_text = "" if content is None else str(content)
            if _is_tool_feedback_message(result_text):
                call_id, _name = pending.pop(0)
                _append_anthropic_message(
                    normalized,
                    "user",
                    [{"type": "tool_result", "tool_use_id": call_id, "content": result_text}],
                )
                continue
            pending = []
        if role == "assistant" and isinstance(content, str):
            content = strip_thinking(content)
        _append_anthropic_message(normalized, role, "" if content is None else str(content))
    return normalized


def _strip_additional_properties(schema: Any) -> Any:
    if isinstance(schema, dict):
        return {
            k: _strip_additional_properties(v)
            for k, v in schema.items()
            if k != "additionalProperties"
        }
    if isinstance(schema, list):
        return [_strip_additional_properties(v) for v in schema]
    return schema


def gemini_tools_from_definitions(
    definitions: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Convert KITT tool definitions into Gemini functionDeclarations."""
    declarations: List[Dict[str, Any]] = []
    for name, desc, schema in _valid_tool_entries(definitions):
        decl: Dict[str, Any] = {
            "name": name,
            "parameters": _strip_additional_properties(schema),
        }
        if desc:
            decl["description"] = desc
        declarations.append(decl)
    return [{"functionDeclarations": declarations}] if declarations else []


def _append_gemini_parts(
    contents: List[Dict[str, Any]],
    role: str,
    parts: List[Dict[str, Any]],
) -> None:
    if not parts:
        return
    if contents and contents[-1]["role"] == role:
        contents[-1]["parts"].extend(parts)
    else:
        contents.append({"role": role, "parts": list(parts)})


def normalize_gemini_contents(
    messages: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Restore Gemini model functionCall / user functionResponse from KITT's loop."""
    from kitt.domain.local_model import strip_thinking

    contents: List[Dict[str, Any]] = []
    pending: List[Tuple[str, str]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        raw_role = str(message.get("role") or "user").lower()
        if raw_role == "system":
            continue
        role = "user" if raw_role in ("user", "human") else "model"
        content = message.get("content")
        if role == "model":
            bridged = _decode_bridge_calls(content)
            if bridged:
                parts: List[Dict[str, Any]] = []
                if bridged[0][3]:
                    parts.append({"text": bridged[0][3]})
                for _call_id, name, arguments, _summary in bridged:
                    parts.append({"functionCall": {"name": name, "args": arguments}})
                _append_gemini_parts(contents, "model", parts)
                pending = [(call_id, name) for call_id, name, _a, _s in bridged]
                continue
        if role == "user" and pending:
            result_text = "" if content is None else str(content)
            if _is_tool_feedback_message(result_text):
                _call_id, name = pending.pop(0)
                _append_gemini_parts(
                    contents,
                    "user",
                    [{"functionResponse": {"name": name, "response": {"output": result_text}}}],
                )
                continue
            pending = []
        if role == "model" and isinstance(content, str):
            content = strip_thinking(content)
        _append_gemini_parts(contents, role, [{"text": "" if content is None else str(content)}])
    return contents


def normalize_ollama_tool_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Restore Ollama native tool_calls / role=tool from KITT's text loop.

    Ollama differs from OpenAI: function.arguments is an object (not a JSON
    string) and tool results carry ``tool_name`` instead of ``tool_call_id``.
    Assistant history is stripped of <think> blocks so reasoning never
    re-enters the next turn's context.
    """
    from kitt.domain.local_model import strip_thinking

    normalized: List[Dict[str, Any]] = []
    pending_names: List[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user")
        content = message.get("content")
        if role == "assistant":
            bridged = _decode_bridge_calls(content)
            if bridged:
                normalized.append({
                    "role": "assistant",
                    "content": bridged[0][3],
                    "tool_calls": [
                        {"function": {"name": name, "arguments": arguments}}
                        for _call_id, name, arguments, _summary in bridged
                    ],
                })
                pending_names = [name for _c, name, _a, _s in bridged]
                continue
            normalized.append({
                "role": "assistant",
                "content": strip_thinking(content) if isinstance(content, str) else content,
            })
            continue
        if role == "user" and pending_names:
            result_text = "" if content is None else str(content)
            if _is_tool_feedback_message(result_text):
                normalized.append({
                    "role": "tool",
                    "tool_name": pending_names.pop(0),
                    "content": result_text,
                })
                continue
            pending_names = []
        normalized.append({"role": role, "content": content})
    return normalized


def _valid_tool_entries(
    definitions: Optional[List[Dict[str, Any]]],
) -> List[Tuple[str, Optional[str], Dict[str, Any]]]:
    entries: List[Tuple[str, Optional[str], Dict[str, Any]]] = []
    seen = set()
    for entry in definitions or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", name)
            or name in seen
        ):
            continue
        seen.add(name)
        raw_desc = entry.get("description")
        desc = raw_desc.strip()[:4096] if isinstance(raw_desc, str) and raw_desc.strip() else None
        entries.append((name, desc, _normalize_parameters(name, entry.get("args"))))
    return entries


def anthropic_tools_from_definitions(
    definitions: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Convert KITT tool definitions into Anthropic Messages API tools."""
    tools: List[Dict[str, Any]] = []
    for name, desc, schema in _valid_tool_entries(definitions):
        tool: Dict[str, Any] = {"name": name, "input_schema": schema}
        if desc:
            tool["description"] = desc
        tools.append(tool)
    if tools:
        tools[-1]["cache_control"] = {"type": "ephemeral"}
    return tools


def _append_anthropic_message(
    normalized: List[Dict[str, Any]],
    role: str,
    content: Any,
) -> None:
    if isinstance(content, str):
        if not content:
            return
        blocks: Any = content
    else:
        blocks = list(content or ())
        if not blocks:
            return
    if not normalized or normalized[-1]["role"] != role:
        normalized.append({"role": role, "content": blocks})
        return
    prev = normalized[-1]["content"]
    prev_blocks = [{"type": "text", "text": prev}] if isinstance(prev, str) else list(prev)
    new_blocks = [{"type": "text", "text": blocks}] if isinstance(blocks, str) else blocks
    normalized[-1]["content"] = prev_blocks + new_blocks


def normalize_anthropic_messages(
    messages: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Restore Anthropic assistant tool_use / user tool_result from KITT's loop."""
    from kitt.domain.local_model import strip_thinking

    normalized: List[Dict[str, Any]] = []
    pending: List[Tuple[str, str]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        raw_role = str(message.get("role") or "user").lower()
        if raw_role == "system":
            continue
        role = "user" if raw_role in ("user", "human") else "assistant"
        content = message.get("content")
        if role == "assistant":
            bridged = _decode_bridge_calls(content)
            if bridged:
                blocks: List[Dict[str, Any]] = []
                if bridged[0][3]:
                    blocks.append({"type": "text", "text": bridged[0][3]})
                for call_id, name, arguments, _summary in bridged:
                    blocks.append({
                        "type": "tool_use",
                        "id": call_id,
                        "name": name,
                        "input": arguments,
                    })
                _append_anthropic_message(normalized, "assistant", blocks)
                pending = [(call_id, name) for call_id, name, _a, _s in bridged]
                continue
        if role == "user" and pending:
            result_text = "" if content is None else str(content)
            if _is_tool_feedback_message(result_text):
                call_id, _name = pending.pop(0)
                _append_anthropic_message(
                    normalized,
                    "user",
                    [{"type": "tool_result", "tool_use_id": call_id, "content": result_text}],
                )
                continue
            pending = []
        if role == "assistant" and isinstance(content, str):
            content = strip_thinking(content)
        _append_anthropic_message(normalized, role, "" if content is None else str(content))
    return normalized


def _strip_additional_properties(schema: Any) -> Any:
    if isinstance(schema, dict):
        return {
            k: _strip_additional_properties(v)
            for k, v in schema.items()
            if k != "additionalProperties"
        }
    if isinstance(schema, list):
        return [_strip_additional_properties(v) for v in schema]
    return schema


def gemini_tools_from_definitions(
    definitions: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Convert KITT tool definitions into Gemini functionDeclarations."""
    declarations: List[Dict[str, Any]] = []
    for name, desc, schema in _valid_tool_entries(definitions):
        decl: Dict[str, Any] = {
            "name": name,
            "parameters": _strip_additional_properties(schema),
        }
        if desc:
            decl["description"] = desc
        declarations.append(decl)
    return [{"functionDeclarations": declarations}] if declarations else []


def _append_gemini_parts(
    contents: List[Dict[str, Any]],
    role: str,
    parts: List[Dict[str, Any]],
) -> None:
    if not parts:
        return
    if contents and contents[-1]["role"] == role:
        contents[-1]["parts"].extend(parts)
    else:
        contents.append({"role": role, "parts": list(parts)})


def normalize_gemini_contents(
    messages: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Restore Gemini model functionCall / user functionResponse from KITT's loop."""
    from kitt.domain.local_model import strip_thinking

    contents: List[Dict[str, Any]] = []
    pending: List[Tuple[str, str]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        raw_role = str(message.get("role") or "user").lower()
        if raw_role == "system":
            continue
        role = "user" if raw_role in ("user", "human") else "model"
        content = message.get("content")
        if role == "model":
            bridged = _decode_bridge_calls(content)
            if bridged:
                parts: List[Dict[str, Any]] = []
                if bridged[0][3]:
                    parts.append({"text": bridged[0][3]})
                for _call_id, name, arguments, _summary in bridged:
                    parts.append({"functionCall": {"name": name, "args": arguments}})
                _append_gemini_parts(contents, "model", parts)
                pending = [(call_id, name) for call_id, name, _a, _s in bridged]
                continue
        if role == "user" and pending:
            result_text = "" if content is None else str(content)
            if _is_tool_feedback_message(result_text):
                _call_id, name = pending.pop(0)
                _append_gemini_parts(
                    contents,
                    "user",
                    [{"functionResponse": {"name": name, "response": {"output": result_text}}}],
                )
                continue
            pending = []
        if role == "model" and isinstance(content, str):
            content = strip_thinking(content)
        _append_gemini_parts(contents, role, [{"text": "" if content is None else str(content)}])
    return contents
