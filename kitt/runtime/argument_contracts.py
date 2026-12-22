"""Shared runtime bounds and model-facing contracts for lean operations."""
from __future__ import annotations

import hashlib
from typing import Any

from kitt.domain.entities import DEFAULT_MAX_FILE_BYTES

MIN_OUTPUT_TOKENS = 64
MAX_OUTPUT_TOKENS = 32_000
TOOL_LIST_DEFAULT_MAX_TOKENS = 600
DEFAULT_OUTPUT_MAX_TOKENS = 1200
TOOL_READ_DEFAULT_MAX_TOKENS = DEFAULT_OUTPUT_MAX_TOKENS
TOOL_PROCESS_DEFAULT_MAX_TOKENS = DEFAULT_OUTPUT_MAX_TOKENS
READ_DEFAULT_MAX_TOKENS = 800
READ_DEFAULT_WINDOW_LINES = 100
READ_MAX_BYTES = DEFAULT_MAX_FILE_BYTES
READ_CONTEXT_DEFAULT_LINES = 20
READ_CONTEXT_MAX_LINES = 200
LIST_DEFAULT_LIMIT = 100
LIST_MAX_ENTRIES = 500
LIST_MAX_DEPTH = 32
SEARCH_DEFAULT_MAX_TOKENS = DEFAULT_OUTPUT_MAX_TOKENS
SEARCH_DEFAULT_MAX_RESULTS = 50
SEARCH_DEFAULT_MAX_PER_FILE = 8
SEARCH_MAX_RESULTS = 500
SEARCH_MAX_PER_FILE = 100
SEARCH_DEFAULT_CONTEXT_LINES = 1
SEARCH_MAX_CONTEXT_LINES = 8
PROCESS_DEFAULT_TIMEOUT_SECONDS = 120
PROCESS_MIN_TIMEOUT_SECONDS = 1
PROCESS_MAX_TIMEOUT_SECONDS = 3600
BATCH_MAX_CALLS = 8
BATCH_ALLOWED_OPERATIONS = frozenset({"repo.read", "repo.list", "repo.search"})
BATCH_ID_PATTERN = r"[A-Za-z][A-Za-z0-9_-]{0,63}"
BATCH_READ_DEFAULT_MAX_TOKENS = READ_DEFAULT_MAX_TOKENS
BATCH_READ_MAX_TOKENS = 1200
BATCH_READ_MAX_WINDOW_LINES = 200
BATCH_SEARCH_DEFAULT_MAX_TOKENS = SEARCH_DEFAULT_MAX_TOKENS
BATCH_SEARCH_MAX_TOKENS = 1200
BATCH_SEARCH_DEFAULT_MAX_RESULTS = 20
BATCH_SEARCH_MAX_RESULTS = 20
BATCH_SEARCH_MAX_QUERY_CHARS = 256
POSITIONAL_SCHEMA = "repo.batch_read/v1|id,operation,path"
POSITIONAL_DIGEST = hashlib.sha256(POSITIONAL_SCHEMA.encode("utf-8")).hexdigest()


def _object(properties: dict[str, Any], required: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(required)}


def _integer(minimum: int, maximum: int | None = None, default: int | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "integer", "minimum": minimum}
    if maximum is not None:
        schema["maximum"] = maximum
    if default is not None:
        schema["default"] = default
    return schema


READ_ARGUMENTS = _object({
    "path": {"type": "string", "minLength": 1, "description": "Workspace-relative path, or an exact absolute path to one eligible external text file (standalone only)."},
    "around_symbol": {"type": "string", "minLength": 1},
    "context_lines": _integer(0, READ_CONTEXT_MAX_LINES, READ_CONTEXT_DEFAULT_LINES),
    "start_line": _integer(1, default=1),
    "end_line": {
        **_integer(1),
        "description": f"Inclusive; defaults to start_line + {READ_DEFAULT_WINDOW_LINES - 1}.",
    },
    "start_byte": _integer(0, READ_MAX_BYTES),
    "line_mode": {"type": "string", "enum": ["lf"], "description": "Optional: use lf for LF-delimited lines; otherwise omit."},
    "limit_lines": _integer(0, 5000),
    "tail_lines": _integer(0, 5000),
    "count_lines": {"type": "boolean"},
    "max_tokens": _integer(MIN_OUTPUT_TOKENS, MAX_OUTPUT_TOKENS, READ_DEFAULT_MAX_TOKENS),
    "max_bytes": _integer(0, READ_MAX_BYTES),
    "expected_file_hash": {"type": "string", "description": "Hash returned by the previous page."},
})
READ_ARGUMENTS["anyOf"] = [{"required": ["path"]}, {"required": ["around_symbol"]}]

LIST_ARGUMENTS = _object({
    "path": {"type": "string", "default": "."},
    "limit": _integer(1, LIST_MAX_ENTRIES, LIST_DEFAULT_LIMIT),
    "recursive": {"type": "boolean", "default": False},
    "depth": _integer(1, LIST_MAX_DEPTH),
    "max_depth": _integer(1, LIST_MAX_DEPTH),
    "name_pattern": {"type": "string", "minLength": 1, "maxLength": 256},
    "entry_type": {"enum": ["file", "directory"]},
    "include_root": {"type": "boolean", "default": False},
})

SEARCH_ARGUMENTS = _object({
    "path": {"type": "string", "description": "Bounded literal search within this file or directory."},
    "recursive": {"type": "boolean", "default": False},
    "depth": _integer(1, LIST_MAX_DEPTH),
    "query": {"type": "string", "minLength": 1, "pattern": r"\S"},
    "pattern": {"type": "string", "minLength": 1, "pattern": r"\S"},
    "regex": {"type": "boolean", "default": False},
    "case_sensitive": {"type": "boolean", "default": False},
    "max_results": _integer(1, SEARCH_MAX_RESULTS, SEARCH_DEFAULT_MAX_RESULTS),
    "limit": _integer(1, SEARCH_MAX_RESULTS),
    "max_per_file": _integer(1, SEARCH_MAX_PER_FILE, SEARCH_DEFAULT_MAX_PER_FILE),
    "max_tokens": _integer(MIN_OUTPUT_TOKENS, MAX_OUTPUT_TOKENS, SEARCH_DEFAULT_MAX_TOKENS),
    "token_budget": _integer(MIN_OUTPUT_TOKENS, MAX_OUTPUT_TOKENS),
    "context_lines": _integer(0, SEARCH_MAX_CONTEXT_LINES, SEARCH_DEFAULT_CONTEXT_LINES),
})
SEARCH_ARGUMENTS["anyOf"] = [{"required": ["query"]}, {"required": ["pattern"]}]


def _batch_read_arguments() -> dict[str, Any]:
    props = dict(READ_ARGUMENTS["properties"])
    props["limit_lines"] = _integer(0, BATCH_READ_MAX_WINDOW_LINES)
    props["tail_lines"] = _integer(0, BATCH_READ_MAX_WINDOW_LINES)
    props["max_tokens"] = _integer(1, BATCH_READ_MAX_TOKENS, BATCH_READ_DEFAULT_MAX_TOKENS)
    props["start_line"] = _integer(1, default=1)
    props["end_line"] = {
        **_integer(1),
        "description": (
            f"Defaults to start_line + {READ_DEFAULT_WINDOW_LINES - 1}; "
            f"must be within {BATCH_READ_MAX_WINDOW_LINES} lines of start_line."
        ),
    }
    schema = _object(props, ("path",))
    return schema


def _batch_search_arguments() -> dict[str, Any]:
    props = dict(SEARCH_ARGUMENTS["properties"])
    props["max_tokens"] = _integer(1, BATCH_SEARCH_MAX_TOKENS, BATCH_SEARCH_DEFAULT_MAX_TOKENS)
    props["token_budget"] = _integer(1, BATCH_SEARCH_MAX_TOKENS)
    props["max_results"] = _integer(1, BATCH_SEARCH_MAX_RESULTS, BATCH_SEARCH_DEFAULT_MAX_RESULTS)
    props["limit"] = _integer(1, BATCH_SEARCH_MAX_RESULTS)
    props["query"] = {"type": "string", "minLength": 1, "maxLength": BATCH_SEARCH_MAX_QUERY_CHARS, "pattern": r"\S"}
    props["pattern"] = {"type": "string", "minLength": 1, "maxLength": BATCH_SEARCH_MAX_QUERY_CHARS, "pattern": r"\S"}
    schema = _object(props)
    schema["anyOf"] = [{"required": ["query"]}, {"required": ["pattern"]}]
    return schema


def _batch_calls(items: dict[str, Any]) -> dict[str, Any]:
    variants = []
    for operation, arguments in items.items():
        variants.append({
            "type": "object",
            "properties": {
                       "id": {"type": "string", "pattern": f"^{BATCH_ID_PATTERN}$", "description": "Unique within the batch."},
                "operation": {"const": operation},
                "arguments": arguments,
            },
            "required": ["id", "operation", "arguments"],
            "additionalProperties": False,
        })
    return {"type": "array", "minItems": 1, "maxItems": BATCH_MAX_CALLS,
            "items": {"oneOf": variants}}


BATCH_READ_ARGUMENTS = {"oneOf": [
  {**_object({"calls": _batch_calls({
    "repo.read": _batch_read_arguments(),
    "repo.list": LIST_ARGUMENTS,
    "repo.search": _batch_search_arguments(),
  })}, ("calls",)), "additionalProperties": False},
  {**_object({
      "calls": {"type": "array", "minItems": 1, "maxItems": BATCH_MAX_CALLS,
                "items": {"type": "object", "properties": {
                    "id": {"type": "string", "pattern": f"^{BATCH_ID_PATTERN}$", "description": "Unique within the batch."},
                    "operation": {"type": "string", "enum": sorted(BATCH_ALLOWED_OPERATIONS)},
                    "path": {"type": "string"},
                }, "required": ["id", "operation", "path"], "additionalProperties": False}},
      "schema_digest": {"const": POSITIONAL_DIGEST},
  }, ("calls", "schema_digest")), "additionalProperties": False},
]}

LEAN_ARGUMENT_CONTRACTS: dict[str, dict[str, Any]] = {
    "repo.read": READ_ARGUMENTS,
    "repo.list": LIST_ARGUMENTS,
    "repo.search": SEARCH_ARGUMENTS,
    "project.probe_env": {**_object({}), "additionalProperties": False},
    "project.build": {**_object({
        "toolchain": {"enum": ["maven", "gradle", "cargo", "node"]},
    }), "additionalProperties": False},
    "project.test": {**_object({
        "toolchain": {"enum": ["maven", "gradle", "cargo", "node"]},
    }), "additionalProperties": False},
    "patch.apply": _object({"patch": {"type": "string"}}, ("patch",)),
    "repo.write_file": _object({
        "path": {"type": "string", "description": (
            "Workspace-relative path, or the exact absolute path of an existing external text file. "
            "External writes require an initial host approval for that file."
        )}, "content": {
            "type": "string",
            "description": f"UTF-8 file content; workspace limit {DEFAULT_MAX_FILE_BYTES} bytes.",
        },
        "expected_content_hash": {"type": "string"},
    }, ("path", "content")),
    "process.run": _object({
        "argv": {"type": "array", "items": {"type": "string", "minLength": 1, "pattern": "^[^\\u0000]+$"}, "minItems": 1},
        "cwd": {"type": "string"},
        "timeout_seconds": _integer(PROCESS_MIN_TIMEOUT_SECONDS, PROCESS_MAX_TIMEOUT_SECONDS, PROCESS_DEFAULT_TIMEOUT_SECONDS),
        "network": {"type": "boolean", "default": False},
        "max_tokens": _integer(MIN_OUTPUT_TOKENS, MAX_OUTPUT_TOKENS, TOOL_PROCESS_DEFAULT_MAX_TOKENS),
        "token_budget": _integer(MIN_OUTPUT_TOKENS, MAX_OUTPUT_TOKENS),
    }, ("argv",)),
    "repo.batch_read": BATCH_READ_ARGUMENTS,
}
LEAN_ARGUMENT_CONTRACTS["process.run"]["additionalProperties"] = False

# Non-lean operation; disclosed on request rather than in every model prompt.
STRUCTURAL_EDIT_ARGUMENTS = {
    **_object({
        "symbol_id": {"type": "string", "description": "Exact path::qualified_name from repo.inspect_symbol."},
        "symbol": {"type": "string", "description": "Qualified name, with a workspace-relative path."},
        "path": {"type": "string"},
        "action": {"type": "string", "enum": ["replace", "replace_text", "replace_body", "rename_local"],
                   "default": "replace"},
        "search": {"type": "string", "description": "Required for replace_text; exactly one match inside the symbol."},
        "replacement": {"type": "string", "description": "Required for replace, replace_text and replace_body. Body lines use the file's indentation."},
        "old_name": {"type": "string", "description": "Local Python identifier for rename_local."},
        "new_name": {"type": "string", "description": "Unused identifier in the same function for rename_local."},
        "expected_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "expected_file_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "intent": {"type": "string", "maxLength": 512},
        "validate_syntax": {"const": True},
    }),
    "oneOf": [{"required": ["symbol_id"]}, {"required": ["symbol", "path"]}],
    "additionalProperties": False,
}


# Disclosed on demand; ordinary turns never pay for these schemas in their prompt.
PUBLIC_WEB_ARGUMENT_CONTRACTS = {
    "web.search": {**_object({"query": {"type": "string", "minLength": 2, "maxLength": 240}}, ("query",)), "additionalProperties": False},
    "web.fetch": {**_object({"url": {"type": "string", "maxLength": 2048},
                            "offset": _integer(0, 512 * 1024, 0),
                            "max_chars": _integer(256, 8000, 4000),
                            "render": {"type": "string", "enum": ["auto", "http", "browser"]}}, ("url",)), "additionalProperties": False},
}


_TYPE_SHORT = {
    "string": "str", "integer": "int", "number": "num",
    "boolean": "bool", "array": "arr", "object": "obj",
}

# One minimal valid example per frequent operation; field lists above stay
# generated from the contracts so examples cannot drift from the schemas.
_GUIDANCE_EXAMPLES = (
    'Omit line_mode for normal reads; if specified, its only valid value is "lf". '
    'Examples: repo.read {"path":"src/app.py"}; '
    'repo.search {"query":"TODO"}; '
    'patch.apply {"patch":"path\\n<<<<<<< SEARCH\\nold\\n=======\\nnew\\n>>>>>>> REPLACE"}; '
    'process.run {"argv":["pytest","-q"]}.'
)


def _required_fields(schema: dict[str, Any]) -> set[str]:
    required = set(schema.get("required") or ())
    for alternative in schema.get("anyOf") or ():
        if isinstance(alternative, dict):
            required.update(alternative.get("required") or ())
    return required


def _field_list(schema: dict[str, Any]) -> str:
    required = _required_fields(schema)
    fields = []
    for name, spec in (schema.get("properties") or {}).items():
        kind = _TYPE_SHORT.get(str((spec or {}).get("type") or ""), "any")
        mark = "*" if name in required else ""
        fields.append(f"{name}{mark}:{kind}")
    return ",".join(fields)


def lean_argument_guidance() -> str:
    """Render the inline loadout from the same seven contracts as discovery.

    ``*`` marks required fields (including anyOf alternatives); types are
    short schema types. Generated from LEAN_ARGUMENT_CONTRACTS, never a
    hand-maintained copy.
    """
    from kitt.runtime.operations import project_tool_wire_enabled

    project_wire = project_tool_wire_enabled()
    rows = ["Arguments (* = required):"]
    for operation, contract in LEAN_ARGUMENT_CONTRACTS.items():
        if operation.startswith("project.") and not project_wire:
            continue
        schema = contract.get("oneOf", [contract])[0]
        rows.append(f"{operation}: {_field_list(schema)}.")
        if operation == "repo.batch_read":
            calls = schema["properties"]["calls"]
            entry_schema = calls["items"]["oneOf"][0]
            rows.append(
                f"Batch entries: {_field_list(entry_schema)}; "
                f"maximum {calls['maxItems']} read-only calls."
            )
    rows.append(_GUIDANCE_EXAMPLES)
    return " ".join(rows)
