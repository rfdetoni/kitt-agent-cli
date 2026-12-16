"""F1 restricted decoding: schema/GBNF generation, route selection by
discovered capability, adapter payloads, fail-closed decoding.

All transports are fakes. The GBNF matcher below is a minimal
backtracking parser for the grammar subset ``schema_to_gbnf`` emits,
so accepted/rejected samples prove the generated grammar itself --
not a reimplementation of it.
"""
from __future__ import annotations

import io
import json
import re

import pytest

from kitt.adapters.providers.backends import ollama as ollama_mod
from kitt.adapters.providers.backends import openai_chat as openai_mod
from kitt.adapters.providers.backends.ollama import OllamaAdapter
from kitt.adapters.providers.backends.openai_chat import OpenAIChatAdapter
from kitt.adapters.providers.constrained import (
    FINAL_OPERATION,
    action_envelope_grammar,
    action_envelope_schema,
    bridge_from_action_envelope,
    decode_action_envelope,
    runtime_operations,
    schema_to_gbnf,
    select_action_route,
)
from kitt.domain.entities import ModelProfile
from kitt.domain.providers import LLMRequest, ProviderRecoverableError
from kitt.domain.tool_protocol import parse_tool_call

OPS = ["repo.read", "patch.apply", "process.run"]
DEFS = [{"name": "kitt_runtime", "description": "runtime",
         "args": {"operation": "string", "arguments": "object"}}]


# --- minimal GBNF matcher (test-only) -----------------------------------------

class _Gbnf:
    """Parse the emitted GBNF subset and match whole strings."""

    def __init__(self, text: str):
        self.rules: dict[str, object] = {}
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            name, _, body = line.partition("::=")
            self.rules[name.strip()] = self._parse_alt(body.strip())
        self._memo: dict = {}

    # -- parsing: alt := seq ("|" seq)* ; seq := item* ;
    #    item := atom quantifier? ; atom := literal | class | name | "(" alt ")"
    def _parse_alt(self, text: str):
        parts, depth, current, i = [], 0, "", 0
        while i < len(text):
            char = text[i]
            if char == '"':
                j = i + 1
                while text[j] != '"':
                    j += 2 if text[j] == "\\" else 1
                current += text[i:j + 1]
                i = j + 1
                continue
            if char == "[":
                j = text.index("]", i)
                current += text[i:j + 1]
                i = j + 1
                continue
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            if char == "|" and depth == 0:
                parts.append(current)
                current = ""
            else:
                current += char
            i += 1
        parts.append(current)
        seqs = [self._parse_seq(part.strip()) for part in parts]
        return ("alt", seqs)

    @staticmethod
    def _class_end(text: str, start: int) -> int:
        position = start + 1
        while position < len(text):
            if text[position] == "\\":
                position += 2
            elif text[position] == "]":
                return position
            else:
                position += 1
        raise ValueError("Unclosed grammar character class")

    def _parse_seq(self, text: str):
        items, i = [], 0
        while i < len(text):
            if text[i].isspace():
                i += 1
                continue
            if text[i] == '"':
                j = i + 1
                while text[j] != '"':
                    j += 2 if text[j] == "\\" else 1
                atom = ("lit", json.loads(text[i:j + 1]))
                i = j + 1
            elif text[i] == "[":
                j = self._class_end(text, i)
                atom = ("class", text[i:j + 1])
                i = j + 1
            elif text[i] == "(":
                depth, j = 1, i + 1
                while depth:
                    if text[j] == '"':
                        j += 1
                        while text[j] != '"':
                            j += 2 if text[j] == "\\" else 1
                    elif text[j] == "[":
                        j = self._class_end(text, j)
                    elif text[j] == "(":
                        depth += 1
                    elif text[j] == ")":
                        depth -= 1
                    j += 1
                atom = self._parse_alt(text[i + 1:j - 1])
                i = j
            else:
                match = re.match(r"[A-Za-z0-9_-]+", text[i:])
                atom = ("ref", match.group(0))
                i += match.end()
            quantifier = (1, 1)
            if i < len(text) and text[i] in "*+?":
                quantifier = {"*": (0, None), "+": (1, None), "?": (0, 1)}[text[i]]
                i += 1
            elif i < len(text) and text[i] == "{":
                j = text.index("}", i)
                lo, _, hi = text[i + 1:j].partition(",")
                quantifier = (int(lo), int(hi) if hi else int(lo))
                i = j + 1
            items.append(("rep", atom, quantifier))
        return ("seq", items)

    # -- matching: node -> set of end positions
    def match(self, text: str) -> bool:
        self._text = text
        self._memo = {}
        return len(text) in self._ends(("ref", "root"), 0)

    def _ends(self, node, pos: int) -> set:
        key = (repr(node), pos)
        if key in self._memo:
            return self._memo[key]
        self._memo[key] = set()  # left-recursion guard
        kind = node[0]
        if kind == "ref":
            result = self._ends(self.rules[node[1]], pos)
        elif kind == "lit":
            literal = node[1]
            result = {pos + len(literal)} \
                if self._text.startswith(literal, pos) else set()
        elif kind == "class":
            if pos < len(self._text) and re.fullmatch(
                    node[1], self._text[pos], flags=re.DOTALL):
                result = {pos + 1}
            else:
                result = set()
        elif kind == "alt":
            result = set()
            for seq in node[1]:
                result |= self._ends(seq, pos)
        elif kind == "seq":
            positions = {pos}
            for item in node[1]:
                positions = {end for start in positions
                             for end in self._ends(item, start)}
                if not positions:
                    break
            result = positions
        elif kind == "rep":
            _, atom, (lo, hi) = node
            result, positions, count = set(), {pos}, 0
            while True:
                if count >= lo:
                    result |= positions
                if hi is not None and count >= hi:
                    break
                nxt = {end for start in positions
                       for end in self._ends(atom, start)}
                if not nxt:
                    break
                if nxt <= positions and count >= lo:
                    break  # nullable atom at fixpoint; more reps add nothing
                positions, count = nxt, count + 1
                if count > len(self._text) + lo + 2:
                    break
        else:  # pragma: no cover
            raise AssertionError(kind)
        self._memo[key] = result
        return result


def _grammar():
    return _Gbnf(action_envelope_grammar(OPS))


# --- schema + grammar generation ----------------------------------------------

def test_schema_restricts_operation_and_requires_arguments():
    schema = action_envelope_schema(OPS)
    assert schema["required"] == ["operation", "arguments"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["operation"]["enum"] == [*OPS, FINAL_OPERATION]
    assert schema["properties"]["arguments"] == {
        "type": "object", "additionalProperties": True}
    # Default catalog is the live operation registry, not a copy.
    live = action_envelope_schema()
    assert live["properties"]["operation"]["enum"] == [
        *runtime_operations(), FINAL_OPERATION]
    assert "repo.read" in runtime_operations()


def test_schema_packed_actions_bounded_for_f3():
    schema = action_envelope_schema(OPS, max_actions=4)
    actions = schema["properties"]["actions"]
    assert actions["minItems"] == 1 and actions["maxItems"] == 4
    assert actions["items"]["properties"]["operation"]["enum"] == [
        *OPS, FINAL_OPERATION]
    with pytest.raises(ValueError):
        action_envelope_schema(OPS, max_actions=5)


@pytest.mark.parametrize("sample", [
    '{"operation":"repo.read","arguments":{"path":"src/app.py"}}',
    '{"operation" : "patch.apply" , "arguments" : {"patch":"a\\nb"}}',
    '{"operation":"process.run","arguments":{"argv":["pytest","-q"],'
    '"timeout_seconds":60,"network":false,"ratio":1.5e2,"note":null}}',
    '{"operation":"repo.read","arguments":{"nested":{"deep":[1,{"x":"y"}]}}}',
    '{"operation":"final_response","arguments":{"content":"done \\u00e9"}}',
    '{"operation":"repo.read","arguments":{}}',
])
def test_grammar_accepts_valid_envelopes(sample):
    assert _grammar().match(sample)


@pytest.mark.parametrize("sample", [
    '{"operation":"evil.run","arguments":{}}',          # outside catalog
    '{"operation":"repo.read"}',                        # missing arguments
    '{"arguments":{},"operation":"repo.read"}',         # key order fixed
    '{"operation":"repo.read","arguments":{},"x":1}',   # extra key
    '{"operation":"repo.read","arguments":[]}',         # arguments not object
    '{"operation":"repo.read","arguments":{"path":}}',  # malformed JSON
    "{'operation':'repo.read','arguments':{}}",         # single quotes
    '{"operation":"repo.read","arguments":{},}',        # trailing comma
    'prose {"operation":"repo.read","arguments":{}}',   # leading prose
    '<kitt-tool>{"operation":"repo.read","arguments":{}}</kitt-tool>',
    '{"operation":"repo.read","arguments":{"n":01}}',   # invalid number
    '',
])
def test_grammar_rejects_invalid_envelopes(sample):
    assert not _grammar().match(sample)


def test_grammar_packed_actions_limit():
    grammar = _Gbnf(action_envelope_grammar(OPS, max_actions=4))
    one = '{"operation":"repo.read","arguments":{}}'
    assert grammar.match('{"actions":[' + one + "]}")
    assert grammar.match('{"actions":[' + ",".join([one] * 4) + "]}")
    assert not grammar.match('{"actions":[' + ",".join([one] * 5) + "]}")
    assert not grammar.match('{"actions":[]}')


def test_schema_to_gbnf_generic_subset_and_unsupported():
    grammar = _Gbnf(schema_to_gbnf({
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "count": {"type": "integer"},
            "tags": {"type": "array", "items": {"type": "string"},
                     "maxItems": 2},
        },
        "required": ["name", "count"],
        "additionalProperties": False,
    }))
    assert grammar.match('{"name":"a","count":3}')
    assert grammar.match('{"name":"a","count":3,"tags":["x","y"]}')
    assert not grammar.match('{"name":"a","count":3,"tags":["x","y","z"]}')
    assert not grammar.match('{"name":"a","count":3.5}')
    assert not grammar.match('{"count":3,"name":"a"}')
    with pytest.raises(ValueError):
        schema_to_gbnf({"type": "string", "pattern": "^a+$"})


# --- fail-closed decoding -------------------------------------------------------

def test_decode_and_bridge_roundtrip_through_host_parser():
    bridge = bridge_from_action_envelope(
        '{"operation":"repo.read","arguments":{"path":"a.py"}}')
    assert parse_tool_call(bridge, explicit_only=True) == (
        "kitt_runtime",
        {"operation": "repo.read", "arguments": {"path": "a.py"}})
    assert bridge_from_action_envelope(
        '{"operation":"final_response","arguments":{"content":"done"}}'
    ) == "done"
    packed = decode_action_envelope(
        '{"actions":[{"operation":"repo.read","arguments":{}},'
        '{"operation":"final_response","arguments":{"content":"x"}}]}', OPS)
    assert [op for op, _ in packed] == ["repo.read", "final_response"]


@pytest.mark.parametrize("sample", [
    '{"operation":"evil.run","arguments":{}}',
    '{"operation":"repo.read","arguments":{},"extra":1}',
    '{"operation":"repo.read","arguments":"path"}',
    '{"operation":"final_response","arguments":{}}',
    '{"actions":[' + ",".join(
        ['{"operation":"repo.read","arguments":{}}'] * 5) + "]}",
    "not json",
    "",
])
def test_decode_rejects_as_recoverable_never_executes(sample):
    with pytest.raises(ProviderRecoverableError) as caught:
        bridge_from_action_envelope(sample)
    assert caught.value.code == "native_tool_call_invalid"


# --- route selection ------------------------------------------------------------

def _profile(**kw):
    base = dict(backend="ollama", model="mock:7b",
                base_url="http://localhost:11434", context_window=16384,
                wire_format="json")
    base.update(kw)
    return ModelProfile(**base)


@pytest.mark.parametrize("profile,expected", [
    (_profile(supports_tools=True), "native"),
    (_profile(supports_tools=False, supports_json=True), "schema"),
    # Ollama structured output is protocol-level even if the flag is off.
    (_profile(supports_tools=False, supports_json=False), "schema"),
    (_profile(backend="lmstudio", base_url="http://localhost:1234/v1",
              supports_tools=False, supports_json=True), "schema"),
    (_profile(backend="vllm", base_url="http://localhost:8000/v1",
              supports_tools=False, supports_json=True), "schema"),
    (_profile(backend="llamacpp", base_url="http://localhost:8080/v1",
              supports_tools=False, supports_json=True), "grammar"),
    (_profile(backend="llamacpp", base_url="http://localhost:8080/v1",
              supports_tools=False, supports_json=False), "grammar"),
    (_profile(backend="llama.cpp", base_url="http://localhost:8080/v1",
              supports_tools=False, supports_json=False), "grammar"),
    (_profile(backend="local", base_url="http://localhost:8080/v1",
              supports_tools=False, supports_json=False), "text"),
    (_profile(backend="kitt-reverse-proxy", protocol="kitt-reverse-proxy",
              supports_tools=False, supports_json=True), "text"),
    (_profile(backend="openai", base_url="https://api.openai.com/v1",
              supports_tools=True, supports_json=True), "native"),
])
def test_route_selection_by_capability(profile, expected):
    route = select_action_route(profile, DEFS)
    assert route.kind == expected
    assert route.structured is (expected in {"schema", "grammar"})
    assert (route.schema is not None) is (expected == "schema")


def test_route_requires_single_runtime_surface_and_tools():
    profile = _profile(supports_tools=False, supports_json=True)
    assert select_action_route(profile, []).kind == "text"
    assert select_action_route(
        profile, [{"name": "read_file", "args": {}}]).kind == "text"
    assert select_action_route(
        profile, DEFS + [{"name": "read_file", "args": {}}]).kind == "text"


# --- adapter payloads (fake transport) ------------------------------------------

class _FakeResponse(io.BytesIO):
    headers: dict = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _capture_ollama(monkeypatch, lines):
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["payload"] = json.loads(req.data.decode())
        return _FakeResponse(
            b"\n".join(json.dumps(x).encode() for x in lines))

    monkeypatch.setattr(ollama_mod, "secure_urlopen", fake_urlopen)
    return captured


def test_ollama_structured_action_sends_format_and_bridges(monkeypatch):
    captured = _capture_ollama(monkeypatch, [
        {"message": {"content": '{"operation":"repo.read",'},
         "done": False},
        {"message": {"content": '"arguments":{"path":"a.py"}}'},
         "done": True},
    ])
    schema = action_envelope_schema(OPS)
    request = LLMRequest(
        model="mock:7b", messages=[{"role": "user", "content": "read"}],
        tool_definitions=DEFS, native_tools=False,
        structured_action=True, response_schema=schema)
    out = "".join(OllamaAdapter().stream(request))
    assert captured["payload"]["format"] == schema
    assert "tools" not in captured["payload"]
    assert parse_tool_call(out, explicit_only=True)[1]["operation"] == "repo.read"


def test_ollama_text_route_sends_no_format(monkeypatch):
    captured = _capture_ollama(monkeypatch, [
        {"message": {"content": "hello"}, "done": True}])
    request = LLMRequest(
        model="mock:7b", messages=[{"role": "user", "content": "hi"}],
        tool_definitions=DEFS, native_tools=False)
    assert "".join(OllamaAdapter().stream(request)) == "hello"
    assert "format" not in captured["payload"]
    assert "tools" not in captured["payload"]


def _sse(content: str) -> bytes:
    chunk = {"choices": [{"delta": {"content": content},
                          "finish_reason": "stop"}]}
    return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()


def _capture_openai(monkeypatch, body: bytes, content_type=None):
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["payload"] = json.loads(req.data.decode())
        response = _FakeResponse(body)
        if content_type:
            response.headers = {"Content-Type": content_type}
        return response

    monkeypatch.setattr(openai_mod, "secure_urlopen", fake_urlopen)
    return captured


def test_openai_schema_route_sends_response_format_no_tools(monkeypatch):
    captured = _capture_openai(monkeypatch, _sse(
        '{"operation":"final_response","arguments":{"content":"done"}}'))
    schema = action_envelope_schema(OPS)
    request = LLMRequest(
        model="mock", base_url="http://localhost:1234/v1",
        messages=[{"role": "user", "content": "hi"}],
        tool_definitions=DEFS, native_tools=False,
        structured_action=True, response_schema=schema)
    assert "".join(OpenAIChatAdapter().stream(request)) == "done"
    payload = captured["payload"]
    assert payload["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "kitt_result", "schema": schema}}
    assert "tools" not in payload and "grammar" not in payload


def test_openai_grammar_route_sends_grammar_no_tools(monkeypatch):
    captured = _capture_openai(monkeypatch, _sse(
        '{"operation":"repo.read","arguments":{"path":"a.py"}}'))
    request = LLMRequest(
        model="mock", base_url="http://localhost:8080/v1",
        messages=[{"role": "user", "content": "hi"}],
        tool_definitions=DEFS, native_tools=False,
        structured_action=True, response_schema=None)
    out = "".join(OpenAIChatAdapter().stream(request))
    payload = captured["payload"]
    assert payload["grammar"].startswith("root ::=")
    assert '\\"repo.read\\"' in payload["grammar"]
    assert "tools" not in payload and "response_format" not in payload
    assert parse_tool_call(out, explicit_only=True)[1]["operation"] == "repo.read"


def test_openai_without_native_tools_sends_no_tools_payload(monkeypatch):
    captured = _capture_openai(monkeypatch, _sse("plain answer"))
    request = LLMRequest(
        model="mock", base_url="http://localhost:8080/v1",
        messages=[{"role": "user", "content": "hi"}],
        tool_definitions=DEFS, native_tools=False)
    assert "".join(OpenAIChatAdapter().stream(request)) == "plain answer"
    assert "tools" not in captured["payload"]
    assert "grammar" not in captured["payload"]
    assert "response_format" not in captured["payload"]


def test_openai_native_route_still_sends_tools(monkeypatch):
    captured = _capture_openai(monkeypatch, _sse("plain answer"))
    request = LLMRequest(
        model="mock", base_url="http://localhost:1234/v1",
        messages=[{"role": "user", "content": "hi"}],
        tool_definitions=DEFS, native_tools=True)
    "".join(OpenAIChatAdapter().stream(request))
    assert captured["payload"]["tools"][0]["function"]["name"] == "kitt_runtime"
    assert "grammar" not in captured["payload"]


# --- guidance -------------------------------------------------------------------

def test_structured_guidance_shorter_than_text_fallback():
    from benchmarks.local_turn import _processor_facade

    facade = _processor_facade()
    structured = facade._tool_instructions(
        ["kitt_runtime"], planned_tools=["kitt_runtime"],
        native_tools=False, structured_action=True)
    fallback = facade._tool_instructions(
        ["kitt_runtime"], planned_tools=["kitt_runtime"], native_tools=False)
    assert "<kitt-tool>" not in structured
    assert "Tool schema:" not in structured
    assert '{"operation":"...","arguments":{...}}' in structured
    assert "final_response" in structured
    assert len(structured) < len(fallback)
    # Argument contracts stay: the server guarantees shape, not semantics.
    assert "repo.read" in structured
