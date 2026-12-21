"""Restricted decoding for local models without native tool calling.

One canonical action envelope, three server-side enforcements:

- native tool calling when discovery says the model supports it;
- a JSON Schema derived from the envelope (Ollama ``format`` /
  OpenAI-compatible ``response_format``) when the profile supports
  structured JSON;
- an equivalent GBNF grammar generated from the same schema for
  llama.cpp-style servers that accept a ``grammar`` field but do not
  advertise JSON-schema support;
- otherwise the historical free-text ``<kitt-tool>`` envelope.

The envelope is the ``kitt_runtime`` tool shape itself --
``{"operation": ..., "arguments": {...}}`` -- with ``operation``
restricted to the live ``OPERATION_SPECS`` catalog plus the synthetic
``final_response`` operation (``arguments={"content": str}``) so a
constrained turn can still end. ``max_actions > 1`` wraps the same
single-action object in ``{"actions": [...]}`` (F3 packing); decoding
already accepts both shapes and returns the action list.

Server constraint is never authorization: every decoded envelope is
re-validated here (exact keys, operation allowlist, object arguments,
size cap) and then flows through the same host policy path as a native
or text tool call via the internal ``<kitt-tool>`` bridge.

This module is adapter-layer: grammar/format details never leak into
domain or application. The only neutral signal crossing into
``LLMRequest`` is ``structured_action`` (the caller wants one
structured action); a populated ``response_schema`` selects the schema
enforcement, its absence on a structured-action request selects the
grammar enforcement in the OpenAI-compatible adapter.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence

from kitt_protocol import MAX_TOOL_ARGUMENT_BYTES, decode_json_object

from kitt.domain.local_model import LOCAL_BACKENDS, is_local_profile, native_tools_supported
from kitt.domain.providers import FinalResponse, ProviderProtocolError, ProviderRecoverableError
from kitt.domain.shell_facade import shell_envelope_schema, shell_wire_supported
from kitt.domain.tool_protocol import MAX_PACKED_ACTIONS, format_tool_call_bridge

FINAL_OPERATION = "final_response"

# Backends whose server accepts a GBNF ``grammar`` payload field.
# llama.cpp also accepts response_format json_schema, but grammar is
# preferred there: the server converts schema to grammar internally, so
# the schema route only adds a build-dependent converter between our
# envelope and the sampler. The GBNF generated here from the same schema
# is deterministic, and host validation is identical either way.
# ``supports_grammar`` on the profile is the neutral discovered signal
# (a generic local backend positively identified as llama.cpp).
_GRAMMAR_BACKENDS = frozenset({"llamacpp", "llama.cpp", "rustingstrata", "strata"})
# Servers whose JSON-Schema enforcement is a documented subset and is
# preferred over grammar when both are available (grammar stays the
# 400 fallback in the adapter). llama.cpp keeps grammar-first: it
# converts schema to grammar server-side anyway.
_SCHEMA_FIRST_BACKENDS = frozenset({"rustingstrata", "strata"})
_LOCALISH_BACKENDS = LOCAL_BACKENDS | _GRAMMAR_BACKENDS


def runtime_operations() -> tuple[str, ...]:
    """Live operation catalog; lazy so adapter import stays cheap."""
    from kitt.runtime.operations import model_visible_operation_names

    return model_visible_operation_names()


def _single_action_schema(operations: Sequence[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "operation": {
                "type": "string",
                "enum": [*operations, FINAL_OPERATION],
            },
            "arguments": {"type": "object", "additionalProperties": True},
        },
        "required": ["operation", "arguments"],
        "additionalProperties": False,
    }


def action_envelope_schema(
    operations: Optional[Iterable[str]] = None, *, max_actions: int = 1,
) -> dict[str, Any]:
    """JSON Schema for the action envelope (single source of truth).

    ``max_actions=1`` is the bare ``{operation, arguments}`` object;
    larger values wrap it in ``{"actions": [...]}`` bounded by
    ``max_actions`` (F3 action packing; production routes pass
    ``MAX_PACKED_ACTIONS``). The GBNF grammar is
    generated from this schema, never hand-maintained beside it.
    """
    ops = tuple(operations) if operations is not None else runtime_operations()
    if not ops or any(not isinstance(op, str) or not op for op in ops):
        raise ValueError("action envelope needs a non-empty operation catalog")
    if FINAL_OPERATION in ops:
        raise ValueError(f"{FINAL_OPERATION!r} is reserved for the final answer")
    single = _single_action_schema(ops)
    if max_actions <= 1:
        return single
    if max_actions > MAX_PACKED_ACTIONS:
        raise ValueError(f"max_actions exceeds the packing bound {MAX_PACKED_ACTIONS}")
    return {
        "type": "object",
        "properties": {
            "actions": {
                "type": "array",
                "minItems": 1,
                "maxItems": max_actions,
                "items": single,
            },
        },
        "required": ["actions"],
        "additionalProperties": False,
    }


# --- schema -> GBNF -----------------------------------------------------------
#
# Supported subset: type object/array/string/integer/number/boolean/null,
# enum, const, properties/required/additionalProperties, items,
# minItems/maxItems, anyOf/oneOf. Numeric/string bounds (minimum,
# minLength, ...) are dropped, making the grammar a superset the host
# validator narrows; pattern/allOf/$ref/not raise instead of silently
# generating a wrong grammar. Object properties are emitted in schema
# declaration order (required first as declared, then optionals), so
# the grammar is a strict subset on key order -- the guidance tells the
# model that order, and constrained decoding enforces it.

_JSON_RULES = (
    'ws ::= [ \\t\\n]*',
    'value ::= object | array | string | number | boolean | null',
    'object ::= "{" ws ( member (ws "," ws member)* )? ws "}"',
    'member ::= string ws ":" ws value',
    'array ::= "[" ws ( value (ws "," ws value)* )? ws "]"',
    'string ::= "\\"" ( [^"\\\\] | "\\\\" (["\\\\/bfnrt] | "u" [0-9a-fA-F] [0-9a-fA-F] [0-9a-fA-F] [0-9a-fA-F]) )* "\\""',
    'number ::= "-"? ("0" | [1-9] [0-9]*) ("." [0-9]+)? ([eE] [-+]? [0-9]+)?',
    'integer ::= "-"? ("0" | [1-9] [0-9]*)',
    'boolean ::= "true" | "false"',
    'null ::= "null"',
)
_UNSUPPORTED = ("pattern", "allOf", "$ref", "not", "if", "contains")


def _gbnf_literal(text: str) -> str:
    """GBNF string literal for exact text (JSON-escaped, then quoted)."""
    return json.dumps(text, ensure_ascii=False)


class _GrammarBuilder:
    def __init__(self) -> None:
        self.rules: list[str] = []
        self._counter = 0

    def _rule(self, body: str) -> str:
        name = f"s{self._counter}"
        self._counter += 1
        self.rules.append(f"{name} ::= {body}")
        return name

    def build(self, schema: Any) -> str:
        if not isinstance(schema, dict):
            raise ValueError("GBNF generation needs a schema object")
        for key in _UNSUPPORTED:
            if key in schema:
                raise ValueError(f"GBNF generation does not support {key!r}")
        if "enum" in schema:
            values = schema["enum"]
            if not isinstance(values, list) or not values:
                raise ValueError("enum must be a non-empty list")
            return self._rule(" | ".join(
                _gbnf_literal(json.dumps(value, ensure_ascii=False))
                for value in values))
        if "const" in schema:
            return self._rule(
                _gbnf_literal(json.dumps(schema["const"], ensure_ascii=False)))
        for combinator in ("anyOf", "oneOf"):
            if combinator in schema:
                variants = schema[combinator]
                if not isinstance(variants, list) or not variants:
                    raise ValueError(f"{combinator} must be a non-empty list")
                return self._rule(" | ".join(self.build(v) for v in variants))
        kind = schema.get("type")
        if isinstance(kind, list):  # e.g. ["string", "null"]
            return self._rule(" | ".join(
                self.build({**schema, "type": item}) for item in kind))
        if kind == "object":
            return self._object(schema)
        if kind == "array":
            return self._array(schema)
        if kind == "string":
            return "string"
        if kind == "integer":
            return "integer"
        if kind == "number":
            return "number"
        if kind == "boolean":
            return "boolean"
        if kind == "null":
            return "null"
        if kind is None and not schema:
            return "value"
        raise ValueError(f"GBNF generation does not support type {kind!r}")

    def _object(self, schema: dict[str, Any]) -> str:
        properties = schema.get("properties") or {}
        if not isinstance(properties, dict):
            raise ValueError("properties must be an object")
        additional = schema.get("additionalProperties", True)
        if not properties:
            if additional is False:
                return self._rule('"{" ws "}"')
            if isinstance(additional, dict) and additional:
                member = self._rule(
                    f"string ws \":\" ws {self.build(additional)}")
                return self._rule(
                    f'"{{" ws ({member} (ws "," ws {member})*)? ws "}}"')
            return "object"
        required = list(schema.get("required") or ())
        parts: list[str] = []
        for name, subschema in properties.items():
            member = self._rule(
                f"{_gbnf_literal(json.dumps(name))} ws \":\" ws "
                f"{self.build(subschema)}")
            parts.append(member if name in required else f"({member})?")
        # Join declared members with commas; optional members carry their
        # own leading comma so any subset stays well-formed. The first
        # declared member is required in every schema we generate; a
        # leading optional would need the same treatment, so reject it
        # rather than emit a grammar that accepts "{, ...}".
        first_required = next(iter(properties)) in required
        if not first_required:
            raise ValueError(
                "GBNF generation needs the first declared property required")
        body = parts[0]
        for part in parts[1:]:
            body += f' (ws "," ws {part[1:-2]})?' if part.endswith(")?") \
                else f' ws "," ws {part}'
        if additional is not False:
            extra = "member" if additional is True else self._rule(
                f"string ws \":\" ws {self.build(additional)}")
            body += f' (ws "," ws {extra})*'
        return self._rule(f'"{{" ws {body} ws "}}"')

    def _array(self, schema: dict[str, Any]) -> str:
        item = self.build(schema.get("items") or {})
        minimum = int(schema.get("minItems") or 0)
        maximum = schema.get("maxItems")
        if maximum is not None:
            maximum = int(maximum)
            if maximum < minimum or maximum < 1:
                raise ValueError("maxItems must be >= max(minItems, 1)")
        if minimum == 0 and maximum is None:
            return self._rule(f'"[" ws ({item} (ws "," ws {item})*)? ws "]"')
        if minimum == 0:
            # Zero or 1..maximum items.
            tail = f' (ws "," ws {item}){{0,{maximum - 1}}}' if maximum > 1 else ""
            return self._rule(f'"[" ws ({item}{tail})? ws "]"')
        body = item + f' (ws "," ws {item}){{{minimum - 1}}}' if minimum > 1 else item
        if maximum is None:
            body += f' (ws "," ws {item})*'
        elif maximum > minimum:
            body += f' (ws "," ws {item}){{0,{maximum - minimum}}}'
        return self._rule(f'"[" ws {body} ws "]"')


def schema_to_gbnf(schema: dict[str, Any]) -> str:
    """Generate a GBNF grammar accepting (a key-ordered subset of) schema."""
    builder = _GrammarBuilder()
    root = builder.build(schema)
    lines = [f"root ::= {root}", *builder.rules, *_JSON_RULES]
    return "\n".join(lines) + "\n"


def action_envelope_grammar(
    operations: Optional[Iterable[str]] = None, *, max_actions: int = 1,
) -> str:
    """GBNF equivalent of :func:`action_envelope_schema`, same source."""
    return schema_to_gbnf(
        action_envelope_schema(operations, max_actions=max_actions))


# --- route selection ----------------------------------------------------------

@dataclass(frozen=True)
class ActionRoute:
    """How one agent-loop request gets its action frame.

    ``kind``: ``native`` (wire tools), ``schema`` (JSON Schema via
    format/response_format), ``grammar`` (GBNF field), ``text``
    (free-text envelope, historical fallback). ``schema`` is populated
    only for the schema route; the grammar is derived from the same
    schema by the adapter that needs it.
    """

    kind: str
    schema: Optional[dict[str, Any]] = None

    @property
    def structured(self) -> bool:
        return self.kind in {"schema", "grammar", "shell"}


def _single_runtime_tool(tool_definitions: Any) -> bool:
    if not isinstance(tool_definitions, (list, tuple)) or len(tool_definitions) != 1:
        return False
    entry = tool_definitions[0]
    return isinstance(entry, dict) and entry.get("name") == "kitt_runtime"


def select_action_route(profile: Any, tool_definitions: Any) -> ActionRoute:
    """Decide native vs restricted vs text from discovered capabilities.

    Restricted decoding only applies to the single ``kitt_runtime``
    surface on local(-ish) servers; cloud profiles keep native tools,
    the reverse proxy keeps its own envelope contract, and anything
    unrecognized falls back to the text envelope.
    """
    if not tool_definitions:
        return ActionRoute("text")
    backend = str(getattr(profile, "backend", "") or "").strip().lower()
    protocol = str(getattr(profile, "protocol", "") or "").strip().lower()
    wire_format = getattr(profile, "wire_format", "shell")
    if not isinstance(wire_format, str) or wire_format not in {"json", "shell"}:
        raise ProviderProtocolError("Unsupported action wire_format")
    if wire_format == "shell" and _single_runtime_tool(tool_definitions) and shell_wire_supported(profile):
        if backend in _SCHEMA_FIRST_BACKENDS and getattr(profile, "supports_json", False):
            return ActionRoute("shell", schema=shell_envelope_schema())
        if (
            getattr(profile, "supports_grammar", False)
            and backend != "ollama"
            and protocol != "ollama-chat"
        ):
            return ActionRoute("shell")
        return ActionRoute("shell", schema=shell_envelope_schema())
    if native_tools_supported(profile):
        return ActionRoute("native")
    if "proxy" in backend or "proxy" in protocol:
        return ActionRoute("text")
    if not _single_runtime_tool(tool_definitions):
        return ActionRoute("text")
    ollama = backend == "ollama" or protocol == "ollama-chat"
    # supports_grammar is only set by positive local-server discovery,
    # so it qualifies a custom-named local backend on its own.
    if not (ollama or backend in _LOCALISH_BACKENDS or is_local_profile(profile)
            or bool(getattr(profile, "supports_grammar", False))):
        return ActionRoute("text")
    if backend in _SCHEMA_FIRST_BACKENDS and bool(
            getattr(profile, "supports_json", False)):
        return ActionRoute("schema", schema=action_envelope_schema(
            max_actions=MAX_PACKED_ACTIONS))
    if backend in _SCHEMA_FIRST_BACKENDS:
        # Schema-first servers report grammar support through
        # discovery; an explicit False is authoritative, not a
        # missing probe to paper over.
        if bool(getattr(profile, "supports_grammar", False)):
            return ActionRoute("grammar")
        return ActionRoute("text")
    if backend in _GRAMMAR_BACKENDS or bool(
            getattr(profile, "supports_grammar", False)):
        return ActionRoute("grammar")
    if ollama or bool(getattr(profile, "supports_json", False)):
        # Ollama format=json|schema is protocol-level, independent of
        # the profile flag (discovery already reports supports_json).
        return ActionRoute("schema", schema=action_envelope_schema(
            max_actions=MAX_PACKED_ACTIONS))
    return ActionRoute("text")


# --- decoding (fail-closed; constraint is not authorization) ------------------

def decode_action_envelope(
    text: str, operations: Optional[Iterable[str]] = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Validate a constrained response into ``[(operation, arguments)]``.

    Accepts the single-action object and the F3 ``{"actions": [...]}``
    wrapper (bounded by ``MAX_PACKED_ACTIONS``). Anything else --
    extra keys, unknown operation, non-object arguments, oversize --
    raises ``ValueError``; callers turn that into a recovery round,
    never an execution.
    """
    allowed = set(operations) if operations is not None else set(runtime_operations())
    frame = decode_json_object(str(text or "").strip())
    if set(frame) == {"actions"}:
        actions = frame["actions"]
        if not isinstance(actions, list) or not 1 <= len(actions) <= MAX_PACKED_ACTIONS:
            raise ValueError("packed actions must be a list of 1..4 actions")
        return [_validate_action(item, allowed) for item in actions]
    return [_validate_action(frame, allowed)]


def _validate_action(item: Any, allowed: set) -> tuple[str, dict[str, Any]]:
    if not isinstance(item, dict) or set(item) != {"operation", "arguments"}:
        raise ValueError("action envelope requires exactly operation and arguments")
    operation, arguments = item["operation"], item["arguments"]
    if not isinstance(operation, str) or (
        operation != FINAL_OPERATION and operation not in allowed
    ):
        raise ValueError(f"operation outside the catalog: {operation!r}")
    if not isinstance(arguments, dict):
        raise ValueError("action arguments must be an object")
    if len(json.dumps(arguments, ensure_ascii=False).encode("utf-8")) \
            > MAX_TOOL_ARGUMENT_BYTES:
        raise ValueError("action arguments exceed protocol limits")
    if operation == FINAL_OPERATION and not isinstance(
        arguments.get("content"), str
    ):
        raise ValueError("final_response requires string arguments.content")
    return operation, arguments


def bridge_from_action_envelope(text: str) -> str:
    """Convert a constrained response to the loop's internal frame.

    Tool actions become concatenated ``<kitt-tool>`` bridges in pack
    order (host policy still authorizes each one; the loop executes a
    pack only when every action is independent read-only, otherwise it
    rejects the whole pack recoverably). A lone ``final_response``
    becomes plain answer text; ``final_response`` packed with tool
    actions is rejected recoverably -- ending the turn and executing
    host actions in one response would blur which evidence the answer
    rests on.
    """
    try:
        actions = decode_action_envelope(text)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ProviderRecoverableError(
            f"Constrained action envelope was invalid ({exc}); "
            "no host action was executed.",
            code="native_tool_call_invalid",
        ) from exc
    if len(actions) == 1 and actions[0][0] == FINAL_OPERATION:
        return FinalResponse(actions[0][1]["content"])
    if any(operation == FINAL_OPERATION for operation, _ in actions):
        raise ProviderRecoverableError(
            "final_response must be the only action; no host action was "
            "executed. Return the tool actions or the final answer alone.",
            code="native_tool_call_invalid",
        )
    bridges = []
    for index, (operation, arguments) in enumerate(actions):
        digest = hashlib.sha256(json.dumps(
            {"operation": operation, "arguments": arguments,
             "index": index}, sort_keys=True,
        ).encode()).hexdigest()[:12]
        bridges.append(format_tool_call_bridge(
            "kitt_runtime",
            {"operation": operation, "arguments": arguments},
            f"call_constrained_{digest}",
        ))
    return "".join(bridges)


# --- JSON Schema subset -------------------------------------------------------
#
# Some local servers enforce only a schema subset (RustingStrata:
# type/properties/required/items/enum/const/anyOf/oneOf/allOf-of-one/
# local $ref; lengths, counts, pattern, format and numeric bounds are
# not checked). Sending keys outside the subset risks a 400 on stricter
# builds and never adds enforcement, so strip them recursively before
# the wire. Host validation of the decoded envelope is unchanged and
# remains the authority (exact keys, operation allowlist, size cap).

_SCHEMA_SUBSET_DROP = frozenset({
    "additionalProperties", "pattern", "format",
    "minLength", "maxLength", "minimum", "maximum",
    "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minItems", "maxItems", "uniqueItems",
    "minProperties", "maxProperties", "not", "if", "then", "else",
    "contains", "propertyNames", "dependencies", "dependentRequired",
    "dependentSchemas", "unevaluatedProperties", "unevaluatedItems",
})


def json_schema_subset(schema: Any) -> Any:
    """Copy of ``schema`` with non-subset keywords removed recursively."""
    if isinstance(schema, dict):
        return {
            key: json_schema_subset(value)
            for key, value in schema.items()
            if key not in _SCHEMA_SUBSET_DROP
        }
    if isinstance(schema, list):
        return [json_schema_subset(item) for item in schema]
    return schema


# Guidance shared by prompt assembly; kept beside the envelope it
# describes so the two cannot drift.
STRUCTURED_ACTION_GUIDANCE = (
    'Emit only one JSON object: {"actions":[{"operation":"...",'
    '"arguments":{...}}]}. No prose, no markdown, no XML tags. '
    "Group independent read-only operations in one response (max 4); "
    "send mutations alone. When the task is done, emit "
    '{"actions":[{"operation":"final_response",'
    '"arguments":{"content":"<final answer>"}}]}.'
)
