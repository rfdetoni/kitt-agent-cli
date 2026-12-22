"""Deterministic edits of a checked symbol span. This module never writes files."""
from __future__ import annotations

import ast
import hashlib
import keyword
import re
import symtable
from pathlib import Path
from typing import Any

from kitt.security.workspace_fs import WorkspaceFileData, WorkspaceFileSystem

MAX_SOURCE_BYTES = 1024 * 1024
MAX_OPERAND_BYTES = 128 * 1024
MAX_RENAME_OCCURRENCES = 4096
_ACTION_FIELDS = {
    "replace": {"replacement"},
    "replace_text": {"search", "replacement"},
    "replace_body": {"replacement"},
    "rename_local": {"old_name", "new_name"},
}
_COMMON_FIELDS = frozenset({
    "action", "symbol_id", "symbol", "path", "expected_hash", "expected_file_hash",
    "validate_syntax", "intent",
})
_PY_DEFINITION = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_NESTED_SCOPE = (*_PY_DEFINITION, ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_REFLECTION = frozenset({"locals", "vars", "eval", "exec", "globals", "dir"})


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def checked_request(fs: WorkspaceFileSystem, args: dict) -> dict:
    """Resolve a qualified selector without searching the repository."""
    action = args.get("action", "replace")
    if not isinstance(action, str) or action not in _ACTION_FIELDS:
        raise ValueError("Unknown structural edit action")
    fields = _ACTION_FIELDS[action]
    if args.keys() - _COMMON_FIELDS - fields:
        raise ValueError("Unknown arguments for structural edit action")
    if args.get("validate_syntax", True) is not True:
        raise ValueError("Structural edits always validate syntax")
    if "symbol_id" in args and "symbol" in args:
        raise ValueError("Use a single symbol selector")
    selector = args.get("symbol_id", args.get("symbol"))
    if not isinstance(selector, str) or not selector.strip() or len(selector) > 1024 or "\x00" in selector:
        raise ValueError("A non-empty symbol selector is required")
    selector = selector.strip()
    path = args.get("path")
    if path is not None and (not isinstance(path, str) or not path or len(path) > 4096):
        raise ValueError("Invalid structural edit path")
    prefix, _, local = selector.partition("::")
    if local and ("symbol_id" in args or "." in Path(prefix).name or "/" in prefix or "\\" in prefix):
        from_id = fs.relative(prefix)
        if path is not None and fs.relative(path) != from_id:
            raise ValueError("Structural edit path and symbol_id disagree")
        path, selector = from_id, local
    elif path is None:
        raise ValueError("Use the exact symbol_id from inspection, or path and qualified symbol")
    else:
        path = fs.relative(path)
    result: dict[str, Any] = {"action": action, "path": path, "symbol_id": f"{path}::{selector}"}
    for key in fields:
        value = args.get(key)
        if not isinstance(value, str) or "\x00" in value or len(value.encode("utf-8")) > MAX_OPERAND_BYTES:
            raise ValueError(f"Missing or invalid structural edit field: {key}")
        result[key] = value
    if "search" in result and not result["search"]:
        raise ValueError("The structural search text must not be empty")
    for key in ("expected_hash", "expected_file_hash"):
        if key in args:
            value = args[key]
            if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
                raise ValueError(f"{key} must be a SHA-256 digest")
            result[key] = value
    if "intent" in args:
        intent = args["intent"]
        if not isinstance(intent, str) or len(intent) > 512 or "\x00" in intent:
            raise ValueError("Invalid structural edit intent")
        result["intent"] = intent
    return result


def observe_symbol(engine, args: dict, data: WorkspaceFileData) -> dict:
    if not data.complete or args.get("expected_file_hash", data.sha256) != data.sha256:
        raise RuntimeError("Optimistic edit conflict: file contents changed")
    if Path(args["path"]).suffix.lower() != ".py" and not engine.status.available:
        raise RuntimeError("This language requires the KITT native symbol parser; use an exact patch instead")
    found = engine.read_symbol(args["symbol_id"])
    symbol = found.get("symbol") if isinstance(found, dict) else None
    if not isinstance(symbol, dict) or symbol.get("id") != args["symbol_id"] or symbol.get("path") != args["path"]:
        raise ValueError("Exact symbol not found or ambiguous; inspect its definition first")
    start, end = symbol.get("start_byte"), symbol.get("end_byte")
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(data.content):
        raise RuntimeError("Structural parser returned an invalid byte range")
    digest = _sha(data.content[start:end])
    if symbol.get("source_hash") != digest or args.get("expected_hash", digest) != digest:
        raise RuntimeError("Optimistic edit conflict: symbol bytes changed")
    return symbol


def _newlines(snippet: str, raw: bytes) -> bytes:
    newline = b"\r\n" if b"\r\n" in raw else b"\r" if b"\r" in raw and b"\n" not in raw else b"\n"
    return snippet.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8").replace(b"\n", newline)


def _line_offsets(raw: bytes) -> list[int]:
    return [0, *(m.end() for m in re.finditer(rb"\r\n|\r|\n", raw)), len(raw)]


def _python_node(text: str, path: str, symbol: dict, offsets: list[int]) -> ast.AST:
    tree = ast.parse(text, filename=path)
    # Match both the definition and the engine's checked span. A nested
    # namesake is not the symbol even if it falls inside the span.
    matches = [
        node for node in ast.walk(tree)
        if isinstance(node, _PY_DEFINITION) and node.name == symbol.get("name")
        and symbol["start_byte"] <= offsets[node.lineno - 1] + node.col_offset < symbol["end_byte"]
        and min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
        <= symbol.get("start_line", 0) <= node.lineno
    ]
    if len(matches) != 1:
        raise ValueError("Structural parser and Python AST do not identify one definition")
    return matches[0]


def _function_scope(text: str, path: str, node) -> symtable.SymbolTable:
    pending = [symtable.symtable(text, path, "exec")]
    matches = []
    while pending:
        table = pending.pop()
        if table.get_name() == node.name and table.get_lineno() == node.lineno:
            matches.append(table)
        pending.extend(table.get_children())
    if len(matches) != 1:
        raise ValueError("Python function has no unique lexical scope")
    return matches[0]


def _rename_local(raw: bytes, text: str, path: str, node, offsets: list[int], old: str, new: str) -> list:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        raise ValueError("rename_local requires a Python function or method")
    if not all(name.isascii() and name.isidentifier() and not keyword.iskeyword(name)
               and not name.startswith("__") and len(name) <= 128 for name in (old, new)) or old == new:
        raise ValueError("Use two different ASCII identifiers without private-name mangling")
    scope = _function_scope(text, path, node)
    if old not in scope.get_identifiers() or new in scope.get_identifiers():
        raise ValueError("Local binding is missing or the new name already exists in scope")
    binding = scope.lookup(old)
    if not binding.is_local() or not binding.is_assigned() or (
        binding.is_parameter() or binding.is_imported() or binding.is_global() or binding.is_nonlocal()
    ):
        raise ValueError("Only ordinary function locals may be renamed")

    edits = []
    original = old.encode("ascii")
    replacement = new.encode("ascii")
    for statement in node.body:
        for item in ast.walk(statement):
            if isinstance(item, _NESTED_SCOPE) or isinstance(item, ast.Name) and item.id in _REFLECTION:
                raise ValueError("Nested scopes or reflective calls require a semantic refactor")
            if (
                isinstance(item, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and item.name == old
                or isinstance(item, ast.MatchMapping) and item.rest == old
            ):
                raise ValueError("Exception and pattern binders are not ordinary local assignments")
            if isinstance(item, ast.Name) and item.id == old:
                start = offsets[item.lineno - 1] + item.col_offset
                end = offsets[item.end_lineno - 1] + item.end_col_offset
                if raw[start:end] != original:
                    raise ValueError("Python token does not match the expected identifier bytes")
                edits.append((start, end, replacement))
                if len(edits) > MAX_RENAME_OCCURRENCES:
                    raise ValueError("Structural rename exceeds its occurrence budget")
    if not edits:
        raise ValueError("No eligible local occurrences found")
    return edits


def _body_edit(raw: bytes, node, offsets: list[int], replacement: str) -> tuple[int, int, bytes]:
    first = node.body[0]
    first_line = min([first.lineno, *(d.lineno for d in getattr(first, "decorator_list", ()))])
    if first_line <= node.lineno:
        raise ValueError("Inline suites require an exact replace_text action")
    start, end = offsets[first_line - 1], offsets[node.end_lineno]
    existing = raw[start:end]
    replacement_raw = _newlines(replacement, existing)
    if existing.endswith((b"\n", b"\r")) and not replacement_raw.endswith((b"\n", b"\r")):
        replacement_raw += b"\r\n" if existing.endswith(b"\r\n") else existing[-1:]
    return start, end, replacement_raw


def plan_edit(path: str, raw: bytes, symbol: dict, args: dict) -> tuple[bytes, dict]:
    """Compute bytes without mutating any file; enforce a disjoint exact region."""
    text = raw.decode("utf-8", "strict")
    action = args["action"]
    start, end = symbol["start_byte"], symbol["end_byte"]
    original = raw[start:end]
    if action == "replace":
        edits = [(start, end, _newlines(args["replacement"], original))]
    elif action == "replace_text":
        needle = _newlines(args["search"], original)
        match = original.find(needle)
        if match < 0 or original.find(needle, match + 1) >= 0:
            raise ValueError("Structural search must match exactly once inside the selected symbol")
        edits = [(start + match, start + match + len(needle), _newlines(args["replacement"], original))]
    else:
        if Path(path).suffix.casefold() != ".py":
            raise ValueError("Python AST is required for body replacement and local rename")
        offsets = _line_offsets(raw)
        node = _python_node(text, path, symbol, offsets)
        if action == "replace_body":
            edits = [_body_edit(raw, node, offsets, args["replacement"])]
        else:
            edits = _rename_local(raw, text, path, node, offsets, args["old_name"], args["new_name"])

    cursor = start
    chunks = []
    for edit_start, edit_end, new in sorted(edits):
        if not cursor <= edit_start < edit_end <= end:
            raise ValueError("Structural change would leave the authorized symbol span")
        chunks.extend((raw[cursor:edit_start], new))
        cursor = edit_end
    chunks.append(raw[cursor:end])
    updated_region = b"".join(chunks)
    updated = raw[:start] + updated_region + raw[end:]
    if len(updated) > MAX_SOURCE_BYTES:
        raise ValueError("Structural edit exceeds source memory budget")
    if Path(path).suffix.casefold() == ".py":
        # Unlike ast.parse(), compile also checks context-sensitive syntax:
        # illegal break/continue/return or unresolved nonlocal bindings.
        compile(updated.decode("utf-8", "strict"), path, "exec", dont_inherit=True)
        if action == "replace_body":
            tree = ast.parse(updated.decode("utf-8", "strict"), filename=path)
            matches = [n for n in ast.walk(tree) if isinstance(n, type(node))
                       and n.name == node.name and n.lineno == node.lineno]
            if len(matches) != 1:
                raise ValueError("Body replacement must preserve one Python definition")
            edit_start, _edit_end, body = edits[0]
            body_end = edit_start + len(body)
            new_offsets = _line_offsets(updated)
            end_of_definition = new_offsets[matches[0].end_lineno]
            residue = updated[end_of_definition:body_end]
            if end_of_definition > body_end or any(
                line.strip() and not line.lstrip().startswith(b"#") for line in residue.splitlines()
            ):
                raise ValueError("Body replacement must stay inside the Python suite")
    return updated, {
        "path": path, "action": action, "changed": updated != raw,
        "old_hash": _sha(original), "new_hash": _sha(updated_region),
        "file_hash": _sha(updated), "regions": len(edits),
    }
