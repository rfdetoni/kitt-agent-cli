import json
import re
from typing import Any, Dict, Optional, Tuple

from kitt_protocol import MAX_TOOL_ARGUMENT_BYTES, decode_json_object

# Synthetic host messages travel in the ``user`` role on providers without a
# developer/tool channel for them. The marker keeps host text unmistakably
# distinct from the human's own words on every route.
HOST_MESSAGE_MARKER = "[HOST — not the user]"


def host_message(content: str) -> str:
    """Label host-generated message text exactly once."""
    text = str(content or "")
    if text.startswith(HOST_MESSAGE_MARKER):
        return text
    return f"{HOST_MESSAGE_MARKER}\n{text}"


TOOL_CALL_OPEN = "<kitt-tool>"
TOOL_CALL_CLOSE = "</kitt-tool>"

# F3 action packing bound: one model response may carry at most this many
# tool calls, and the loop only executes a pack when every call is an
# independent read-only operation. Single source for the constrained
# schema/grammar, the native adapters and the explicit-envelope parser.
MAX_PACKED_ACTIONS = 4


def format_tool_call_bridge(name: str, arguments: Dict[str, Any],
                            call_id: str) -> str:
    """One internal ``<kitt-tool>`` envelope; a pack concatenates these."""
    bridge = {"id": call_id, "name": name, "arguments": arguments}
    return (
        TOOL_CALL_OPEN
        + json.dumps(bridge, ensure_ascii=False)
        .replace("<", "\\u003c").replace(">", "\\u003e")
        + TOOL_CALL_CLOSE
    )

CANONICAL_TOOLS = {
    "kitt_runtime": "kitt_runtime",
    "write_file": "write_file",
    "write": "write_file",
    "create_file": "write_file",
    "save_file": "write_file",
    "create_directory": "create_directory",
    "createdirectory": "create_directory",
    "mkdir": "create_directory",
    "apply_patch": "apply_patch",
    "patch": "apply_patch",
    "edit_file": "apply_patch",
    "edit": "apply_patch",
    "read_file": "read_file",
    "read": "read_file",
    "view_file": "read_file",
    "run_command": "run_command",
    "bash": "run_command",
    "exec": "run_command",
    "terminal": "run_command",
    "command": "run_command",
    "sh": "run_command",
    "list_files": "list_files",
    "ls": "list_files",
    "list_dir": "list_files",
    "dir": "list_files",
    "repository_map": "repository_map",
    "repomap": "repository_map",
    "search": "search",
    "python_compute": "python_compute",
    "git_status": "git_status",
    "git_diff": "git_diff",
    "artifact_store": "artifact_store",
    "artifact_read": "artifact_read",
    "artifact_list": "artifact_list",
    "queue_input": "queue_input",
    "goal_create": "goal_create",
    "goal_add_gate": "goal_add_gate",
    "child_spawn": "child_spawn",
    "harness_remember": "harness_remember",
}


def _unescape_json_string_content(raw: str) -> str:
    """Best-effort unescape for JSON string content."""
    res = []
    i = 0
    n = len(raw)
    while i < n:
        if raw[i] == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "n":
                res.append("\n")
                i += 2
            elif nxt == "r":
                res.append("\r")
                i += 2
            elif nxt == "t":
                res.append("\t")
                i += 2
            elif nxt == '"':
                res.append('"')
                i += 2
            elif nxt == "\\":
                res.append("\\")
                i += 2
            elif nxt == "/":
                res.append("/")
                i += 2
            else:
                res.append(nxt)
                i += 2
        else:
            res.append(raw[i])
            i += 1
    return "".join(res)


def _strip_think_blocks(text: str) -> str:
    """Removes <think>...</think> and <thought>...</thought> blocks from text."""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    cleaned = re.sub(r"<thought>.*?</thought>", "", cleaned, flags=re.DOTALL | re.IGNORECASE)
    return cleaned.strip()


def _strip_leading_think_blocks(text: str) -> str:
    """Strip only leading <think>/<thought> blocks so outer boundaries stay intact."""
    return re.sub(
        r"^(?:\s*<(?:think|thought)>.*?</(?:think|thought)>\s*)+",
        "",
        text.strip(),
        flags=re.DOTALL | re.IGNORECASE,
    ).strip()


def _strip_markdown_fences(s: str) -> str:
    """Strips outer markdown code fences from a string."""
    cleaned = s.strip()
    if cleaned.startswith("```"):
        m = re.match(r"^```(?:json|xml|html|text)?\s*(.*?)\s*```$", cleaned, re.DOTALL | re.IGNORECASE)
        if m:
            return m.group(1).strip()
        first_nl = cleaned.find("\n")
        if first_nl != -1:
            cleaned = cleaned[first_nl + 1 :]
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]
    return cleaned.strip()


def _parse_directory_call(text: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Normalize direct and namespaced directory calls emitted by tool bridges."""
    match = re.search(
        r"\b(?:(?:repo)\.)?(?:create_directory|createdirectory|mkdir)\s*\(\s*"
        r"(?:(?:operation\s*=\s*[\"']?repo\.create_directory[\"']?\s*,\s*)?)"
        r"(?:path\s*=\s*)?(?:[\"'](?P<quoted>[^\"']+)[\"']|(?P<bare>[^,\)]+))\s*\)",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    path = (match.group("quoted") or match.group("bare") or "").strip()
    if not path:
        return None
    if re.search(r"operation\s*=\s*[\"']?repo\.create_directory", match.group(0), re.IGNORECASE):
        return "kitt_runtime", {
            "operation": "repo.create_directory",
            "arguments": {"path": path},
        }
    return "create_directory", {"path": path}


def extract_tool_reasoning_summary(text: str) -> str:
    """Extract a bounded public action summary from a KITT tool bridge.

    This is not chain-of-thought. It is the explicit <=400 character
    reasoning_summary produced by the agent contract for user-visible progress.
    """
    if not isinstance(text, str) or not text:
        return ""
    match = re.search(
        r"<kitt-tool>\s*(\{[\s\S]*?\})\s*</kitt-tool>",
        text,
        re.IGNORECASE,
    )
    if not match:
        return ""
    try:
        value = json.loads(match.group(1), strict=False)
    except (json.JSONDecodeError, RecursionError):
        return ""
    if not isinstance(value, dict):
        return ""
    summary = value.get("reasoning_summary")
    if not isinstance(summary, str):
        return ""
    return " ".join(summary.split())[:400]


def _parse_explicit_envelopes(
    canonical: str,
) -> list[Tuple[str, Dict[str, Any]]]:
    """Parse 1..MAX_PACKED_ACTIONS consecutive explicit envelopes.

    Agent-loop is an execution boundary: model prose and quoted code never
    grant host tool authority, so the whole response must be envelopes
    (whitespace between them) and nothing else. Anything malformed, mixed
    with prose, or over the packing bound raises ``ValueError`` -- the
    caller turns that into a recovery round, never a partial execution.
    """
    for opening, closing in (
        (TOOL_CALL_OPEN, TOOL_CALL_CLOSE),
        ("<tool_call>", "</tool_call>"),
    ):
        if not canonical.startswith(opening):
            continue
        calls: list[Tuple[str, Dict[str, Any]]] = []
        rest = canonical
        while rest:
            if not rest.startswith(opening):
                raise ValueError("Incomplete explicit host tool envelope")
            end = rest.find(closing)
            if end == -1:
                raise ValueError("Incomplete explicit host tool envelope")
            frame = decode_json_object(rest[len(opening):end].strip())
            if set(frame) - {"id", "name", "arguments", "reasoning_summary"}:
                raise ValueError("Unexpected explicit host tool fields")
            name, arguments = frame.get("name"), frame.get("arguments")
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", name):
                raise ValueError("Invalid explicit host tool name")
            if not isinstance(arguments, dict):
                raise ValueError("Explicit host tool arguments must be an object")
            if len(json.dumps(arguments, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_TOOL_ARGUMENT_BYTES:
                raise ValueError("Explicit host tool arguments exceed 64 KiB")
            calls.append((CANONICAL_TOOLS.get(name.lower(), name), arguments))
            if len(calls) > MAX_PACKED_ACTIONS:
                raise ValueError(
                    f"Packed response exceeds {MAX_PACKED_ACTIONS} tool calls")
            rest = rest[end + len(closing):].strip()
        return calls
    return []


def repair_trailing_frame_comma(value: str) -> str | None:
    """One syntactic repair of a complete explicit JSON object.

    Never invent missing values, terminators, operations or authority. The
    caller must still run the canonical parser and existing host policy.
    """
    if not isinstance(value, str) or len(value) > MAX_TOOL_ARGUMENT_BYTES:
        return None
    raw = value.strip()
    tagged = raw.startswith(TOOL_CALL_OPEN) and raw.endswith(TOOL_CALL_CLOSE)
    body = raw[len(TOOL_CALL_OPEN):-len(TOOL_CALL_CLOSE)].strip() if tagged else raw
    if not body.startswith("{") or not re.search(r",\s*}\Z", body):
        return None
    candidate = re.sub(r",\s*}\Z", "}", body, count=1)
    try:
        decode_json_object(candidate)
    except (ValueError, TypeError, RecursionError):
        return None
    return f"{TOOL_CALL_OPEN}{candidate}{TOOL_CALL_CLOSE}" if tagged else candidate


def parse_tool_calls(
    text: str, *, explicit_only: bool = False,
) -> Optional[list[Tuple[str, Dict[str, Any]]]]:
    """All tool calls in one model response, in emission order.

    ``explicit_only`` accepts a pack of 1..MAX_PACKED_ACTIONS consecutive
    envelopes (native parallel calls and constrained ``{"actions":[...]}``
    both bridge to that frame); the free-text route keeps the historical
    single-call heuristics, so it can never produce a pack. Returns
    ``None`` when the response carries no tool call.
    """
    if not text:
        return None
    if explicit_only:
        canonical = _strip_markdown_fences(_strip_leading_think_blocks(text))
        if not canonical.startswith("{"):
            calls = _parse_explicit_envelopes(canonical)
            if calls:
                return calls
    call = parse_tool_call(text, explicit_only=explicit_only)
    return [call] if call is not None else None


def parse_tool_call(text: str, *, explicit_only: bool = False) -> Optional[Tuple[str, Dict[str, Any]]]:
    if not text:
        return None

    canonical = _strip_markdown_fences(_strip_leading_think_blocks(text))
    if canonical.startswith("{"):
        # Decode before legacy heuristics: malformed or competing JSON must
        # never turn into a different executable tool call.
        frame = decode_json_object(canonical)
        if "action" in frame:
            if not isinstance(frame["action"], str) or frame["action"] not in {"use_tool", "final_response", "request_workspace", "request_tools"}:
                raise ValueError("Unknown JSON host action")
            if frame["action"] != "use_tool":
                return None
            if set(frame) != {"action", "tool", "tool_input", "content", "reasoning_summary", "loop"}:
                raise ValueError("JSON host action requires the canonical six fields")
            if frame["content"] is not None:
                raise ValueError("JSON host tool action requires content=null")
            name, arguments = frame.get("tool"), frame.get("tool_input")
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", name):
                raise ValueError("Invalid JSON host tool name")
            if not isinstance(arguments, dict):
                raise ValueError("JSON host tool action requires object tool_input")
            if len(json.dumps(arguments, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_TOOL_ARGUMENT_BYTES:
                raise ValueError("JSON host tool arguments exceed 64 KiB")
            return CANONICAL_TOOLS.get(name.lower(), name), arguments
    if explicit_only:
        calls = _parse_explicit_envelopes(canonical)
        if not calls:
            return None
        if len(calls) > 1:
            # Single-call callers must never silently drop packed actions.
            raise ValueError(
                f"Packed response carries {len(calls)} tool calls; "
                "parse_tool_calls is required")
        return calls[0]

    if canonical.startswith(TOOL_CALL_OPEN):
        if not canonical.endswith(TOOL_CALL_CLOSE):
            raise ValueError("Incomplete kitt-tool envelope")
        try:
            body = _strip_markdown_fences(canonical[len(TOOL_CALL_OPEN):-len(TOOL_CALL_CLOSE)])
            value = json.loads(body, strict=False)
        except (json.JSONDecodeError, RecursionError) as exc:
            raise ValueError("Invalid kitt-tool envelope JSON") from exc
        if not isinstance(value, dict):
            raise ValueError("kitt-tool payload must be an object")
        name, arguments = value.get("name"), value.get("arguments")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", name):
            raise ValueError("Invalid kitt-tool name")
        if not isinstance(arguments, dict):
            raise ValueError("kitt-tool arguments must be an object")
        return CANONICAL_TOOLS.get(name.lower(), name), arguments

    cleaned_text = _strip_think_blocks(text)
    if not cleaned_text:
        return None

    directory_call = _parse_directory_call(cleaned_text)
    if directory_call is not None:
        return directory_call

    if "<<<<<<< SEARCH" in cleaned_text and "=======" in cleaned_text and ">>>>>>> REPLACE" in cleaned_text:
        if not ("<kitt-tool>" in cleaned_text or "<tool>" in cleaned_text or '"name"' in cleaned_text):
            return "apply_patch", {"patch": cleaned_text.strip()}

    xml_write = re.search(r'<write_file(?:\s+path="([^"]+)")?>(.*?)(?:</write_file>|$)', cleaned_text, re.DOTALL | re.IGNORECASE)
    if xml_write:
        path = xml_write.group(1) or ""
        content = xml_write.group(2)
        if not path:
            path_tag = re.search(r"<path>(.*?)</path>", content, re.DOTALL | re.IGNORECASE)
            content_tag = re.search(r"<content>(.*?)</content>", content, re.DOTALL | re.IGNORECASE)
            if path_tag:
                path = path_tag.group(1).strip()
                content = content_tag.group(1) if content_tag else re.sub(r"<path>.*?</path>", "", content, flags=re.DOTALL).strip()
        if path:
            return "write_file", {"path": path, "content": content}

    func_match = re.search(r'\b(write_file|write|apply_patch|patch|read_file|read|run_command|bash|list_files|create_directory|mkdir|search)\s*\(\s*(?:path\s*=\s*)?["\']([^"\']+)["\'](?:\s*,\s*(?:content|patch|command|query)\s*=\s*["\']([\s\S]*?)["\'])?\s*\)', cleaned_text, re.IGNORECASE)
    if func_match:
        tname = CANONICAL_TOOLS.get(func_match.group(1).lower(), func_match.group(1).lower())
        arg1 = func_match.group(2)
        arg2 = func_match.group(3) or ""
        if tname == "write_file":
            return tname, {"path": arg1, "content": arg2}
        elif tname == "apply_patch":
            return tname, {"patch": arg1 if not arg2 else arg2}
        elif tname == "read_file":
            return tname, {"path": arg1}
        elif tname == "run_command":
            return tname, {"command": arg1}
        elif tname == "create_directory":
            return tname, {"path": arg1}
        elif tname == "search":
            return tname, {"query": arg1}

    body = ""
    for tag_open, tag_close in [
        (TOOL_CALL_OPEN, TOOL_CALL_CLOSE),
        ("<tool>", "</tool>"),
        ("<tool_call>", "</tool_call>"),
        ("<function_call>", "</function_call>"),
        ("<kitt_tool>", "</kitt_tool>"),
    ]:
        start_idx = cleaned_text.find(tag_open)
        if start_idx != -1:
            raw_inside = cleaned_text[start_idx + len(tag_open) :]
            end_idx = raw_inside.find(tag_close)
            if end_idx != -1:
                body = raw_inside[:end_idx]
            else:
                body = raw_inside
            break

    if not body:
        code_blocks = re.findall(r'```(?:json)?\s*(\{[\s\S]*?\})\s*```', cleaned_text, re.IGNORECASE)
        for cb in code_blocks:
            if re.search(r'"(?:name|tool|action|function)"\s*:', cb):
                body = cb
                break

    if not body:
        m = re.search(r'\{\s*"(?:name|tool|action|function)"\s*:\s*"([a-zA-Z0-9_-]+)"', cleaned_text)
        if m:
            raw_body = cleaned_text[m.start() :]
            brace_count = 0
            end_pos = -1
            for idx, ch in enumerate(raw_body):
                if ch == "{":
                    brace_count += 1
                elif ch == "}":
                    brace_count -= 1
                    if brace_count == 0:
                        end_pos = idx + 1
                        break
            body = raw_body[:end_pos].strip() if end_pos != -1 else raw_body.strip()

    if not body:
        cb_tagged = re.search(r'```[a-zA-Z0-9_-]+[:\s]+(?:path|filename|file)?=?["\']?([a-zA-Z0-9_\-./\\]+\.[a-zA-Z0-9]+)["\']?\s*\n([\s\S]*?)```', cleaned_text)
        if cb_tagged:
            path = cb_tagged.group(1).strip()
            content = cb_tagged.group(2)
            if "<<<<<<< SEARCH" in content and "=======" in content and ">>>>>>> REPLACE" in content:
                return "apply_patch", {"patch": f"{path}\n{content}"}
            return "write_file", {"path": path, "content": content}

        labeled_cb = re.search(
            r'([a-zA-Z0-9_\-./\\]+\.(?:html|htm|py|js|ts|jsx|tsx|css|json|md|txt|sh|bash|toml|yaml|yml|rs|go|sql|c|cpp|h|hpp))\b[^\n]*\n+```(?:[a-zA-Z0-9_-]+)?\s*\n([\s\S]*?)```',
            cleaned_text,
            re.IGNORECASE
        )
        if labeled_cb:
            path = labeled_cb.group(1).strip().strip("`'\"*:()[]{}")
            content = labeled_cb.group(2)
            if "<<<<<<< SEARCH" in content and "=======" in content and ">>>>>>> REPLACE" in content:
                return "apply_patch", {"patch": f"{path}\n{content}"}
            return "write_file", {"path": path, "content": content}

        return None

    body = _strip_markdown_fences(body)
    if not body:
        raise ValueError("Incomplete tool envelope")

    try:
        val = json.loads(body, strict=False)
        if isinstance(val, dict):
            raw_name = val.get("name") or val.get("tool") or val.get("action") or val.get("function")
            if isinstance(raw_name, str):
                tool_name = CANONICAL_TOOLS.get(raw_name.lower(), raw_name.lower())
                args = val.get("arguments") or val.get("parameters") or val.get("action_input") or val.get("input")
                if isinstance(args, dict):
                    return tool_name, args
                elif isinstance(args, str):
                    try:
                        parsed_inner = json.loads(args, strict=False)
                        if isinstance(parsed_inner, dict):
                            return tool_name, parsed_inner
                    except Exception:
                        pass
                flat_args = {k: v for k, v in val.items() if k not in ("name", "tool", "action", "function", "type", "id")}
                if flat_args:
                    return tool_name, flat_args
                return tool_name, {}
    except Exception:
        pass

    name_match = re.search(r'"(?:name|tool|action|function)"\s*:\s*"([a-zA-Z0-9_-]+)"', body)
    if name_match:
        raw_name = name_match.group(1)
        tool_name = CANONICAL_TOOLS.get(raw_name.lower(), raw_name.lower())

        if tool_name == "write_file":
            path_match = re.search(r'"(?:path|filename|file|target)"\s*:\s*"([^"]+)"', body)
            content_marker = re.search(r'"(?:content|text|body)"\s*:\s*"', body)
            if path_match and content_marker:
                path = path_match.group(1)
                c_start = content_marker.end()
                trailing_match = re.search(r'"\s*(?:,\s*"[^"]+"\s*:\s*"[^"]+"\s*)?\}\s*\}?$', body)
                if trailing_match:
                    c_end = trailing_match.start()
                else:
                    c_end = body.rfind('"')
                if c_end > c_start:
                    raw_content = body[c_start:c_end]
                    return tool_name, {"path": path, "content": _unescape_json_string_content(raw_content)}

        elif tool_name == "apply_patch":
            patch_marker = re.search(r'"(?:patch|diff)"\s*:\s*"', body)
            if patch_marker:
                p_start = patch_marker.end()
                trailing_match = re.search(r'"\s*\}\s*\}?$', body)
                p_end = trailing_match.start() if trailing_match else body.rfind('"')
                if p_end > p_start:
                    raw_patch = body[p_start:p_end]
                    return tool_name, {"patch": _unescape_json_string_content(raw_patch)}
            if "<<<<<<< SEARCH" in body and "=======" in body and ">>>>>>> REPLACE" in body:
                diff_start = body.find("<<<<<<< SEARCH")
                lines_before = body[:diff_start].strip().splitlines()
                filename = lines_before[-1].strip() if lines_before else ""
                diff_end = body.rfind(">>>>>>> REPLACE") + len(">>>>>>> REPLACE")
                raw_diff = body[diff_start:diff_end]
                full_patch = f"{filename}\n{raw_diff}" if filename and not filename.startswith("{") else raw_diff
                return tool_name, {"patch": full_patch}

        elif tool_name in ("read_file", "list_files", "create_directory", "run_command", "search"):
            path_match = re.search(r'"(?:path|filename|file|command|cmd|query)"\s*:\s*"([^"]+)"', body)
            if path_match:
                key = "command" if tool_name == "run_command" else ("query" if tool_name == "search" else "path")
                return tool_name, {key: path_match.group(1)}

    try:
        from kitt.domain.context_schema import ContextFilterSchemaValidator

        val = ContextFilterSchemaValidator._parse_json_robust(body)
        if isinstance(val, dict):
            raw_name = val.get("name") or val.get("tool") or val.get("action")
            if isinstance(raw_name, str):
                tool_name = CANONICAL_TOOLS.get(raw_name.lower(), raw_name.lower())
                args = val.get("arguments") or val.get("parameters") or val.get("action_input")
                if isinstance(args, dict):
                    return tool_name, args
                flat_args = {k: v for k, v in val.items() if k not in ("name", "tool", "action", "type", "id")}
                if flat_args:
                    return tool_name, flat_args
                return tool_name, {}
    except Exception:
        pass

    raise ValueError("Incomplete or invalid kitt-tool envelope JSON")