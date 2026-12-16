"""F3 action packing: 2-4 independent read-only calls per model response.

Packing never widens authority: a pack containing a mutation or an
unknown operation is rejected whole (recoverable, nothing executed),
each packed action still passes policy/approval individually in
``registry.execute_tool``, an approval-requiring packed action is
recorded not-executed instead of surfacing a mid-pack approval, and
the aggregate output budget is the single-action cap split evenly.
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from kitt.adapters.providers.backends.ollama import _bridge_from_tool_calls
from kitt.adapters.providers.constrained import (
    STRUCTURED_ACTION_GUIDANCE,
    action_envelope_grammar,
    bridge_from_action_envelope,
    select_action_route,
)
from kitt.core.execution_request import ExecutionRequest
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_events import ToolCompleted, ToolStarted, TurnBlocked
from kitt.core.turn_tool_helpers import is_read_only_tool_call
from kitt.core.turn_tool_loop import TurnToolLoopMixin
from kitt.domain.entities import ModelProfile
from kitt.domain.providers import ProviderRecoverableError
from kitt.domain.tool_protocol import (
    format_tool_call_bridge,
    parse_tool_call,
    parse_tool_calls,
)
from kitt.security.context import ExecutionSecurityContext
from kitt.tools.models import ToolResult


def _read(path):
    return ("kitt_runtime", {"operation": "repo.read",
                             "arguments": {"path": path}})


def _pack_text(calls):
    return "".join(
        format_tool_call_bridge(name, args, f"call_{i}")
        for i, (name, args) in enumerate(calls))


class _FakeLoop(TurnToolLoopMixin):
    """Scripted model responses + recording registry (loop harness)."""

    def __init__(self, responses, execute):
        self.cancelled_turns = set()
        self.config = RuntimeConfig()
        self.turn_guard = SimpleNamespace(
            begin=lambda _tid: True, end=lambda _tid: None)
        self.diff_parser = SimpleNamespace(
            parse=lambda _p: False, format=lambda _p: "")
        self.registry = SimpleNamespace(
            execute_tool=execute, artifact_tools=None)
        self._responses = list(responses)
        self.seen_messages = []

    def _rebudget_execution_messages(self, *_a, **_kw):
        return None

    def _compact_consumed_tool_results(self, *_a, **_kw):
        return 0

    def _record_latency(self, *_a, **_kw):
        return None

    def _provider_session_key(self, *_a, **_kw):
        return "sess"

    def _paths_from_tool(self, *_a, **_kw):
        return []

    def _fit_tool_output(self, _system, _messages, output, *_a, **_kw):
        return str(output or "")

    def _stream_execution_response(self, _client, messages, *_a, **_kw):
        self.seen_messages.append([dict(m) for m in messages])
        yield self._responses.pop(0), None


def _run(loop):
    cmd = TurnCommand(conversation_id="conv_1", prompt="read files")
    req = ExecutionRequest(
        system_prompt="sys",
        messages=[{"role": "user", "content": "read"}],
        enabled_tools=["kitt_runtime"],
        tool_definitions=[{"name": "kitt_runtime", "args": {}}],
        agent_route="agent-loop",
    )
    sec = ExecutionSecurityContext(
        workspace_id="ws", conversation_id="conv_1", turn_id=cmd.turn_id,
        origin="MODEL", principal_type="USER", principal_id="u1",
        capabilities=frozenset(), trace_id="trace_1",
    )
    profile = ModelProfile(backend="ollama", model="mock:7b",
                           context_window=16384)
    events, final, messages = [], None, None
    for event, response, msgs in loop._execute_tool_loop_core(
            cmd, req, profile, MagicMock(), "ws", sec):
        if event is not None:
            events.append(event)
        if response is not None:
            final, messages = response, msgs
    return events, final, messages


def _ok_execute(record):
    def execute(name, args, **_kw):
        record.append((name, args))
        path = (args.get("arguments") or {}).get("path", "?")
        return ToolResult(success=True, output=f"content of {path}")
    return execute


def test_context_budget_failure_is_recoverable():
    from kitt.core.turn_events import TurnFailed
    from kitt.domain.context_projection import ContextBudgetExceeded

    loop = _FakeLoop([], _ok_execute([]))
    def over_budget(*_args, **_kwargs):
        raise ContextBudgetExceeded("Protected user intent and live tool evidence exceed the model input budget")
    loop._rebudget_execution_messages = over_budget
    events, _, _ = _run(loop)
    failure = next(event for event in events if isinstance(event, TurnFailed))
    assert failure.recoverable
    assert "shorten the request" in failure.error


# --- parser / classifier ------------------------------------------------------

def test_parse_tool_calls_pack_and_bounds():
    text = _pack_text([_read("a.py"), _read("b.py")])
    assert parse_tool_calls(text, explicit_only=True) == [
        _read("a.py"), _read("b.py")]
    with pytest.raises(ValueError):
        parse_tool_call(text, explicit_only=True)  # never silently drop
    five = _pack_text([_read(f"{i}.py") for i in range(5)])
    with pytest.raises(ValueError):
        parse_tool_calls(five, explicit_only=True)
    with pytest.raises(ValueError):
        parse_tool_calls(text + "prose", explicit_only=True)
    # Free-text route never produces a pack: it fails closed instead.
    with pytest.raises(ValueError):
        parse_tool_calls(text)


def test_read_only_classifier_fail_closed():
    assert is_read_only_tool_call(*_read("a.py"))
    assert is_read_only_tool_call(
        "kitt_runtime", {"operation": "repo.batch_read", "arguments": {}})
    assert is_read_only_tool_call("read_file", {"path": "a.py"})
    for name, args in [
        ("kitt_runtime", {"operation": "repo.write_file", "arguments": {}}),
        ("kitt_runtime", {"operation": "process.run", "arguments": {}}),
        ("kitt_runtime", {"operation": "evil.run", "arguments": {}}),
        ("kitt_runtime", {"arguments": {}}),
        ("write_file", {"path": "a.py"}),
        ("run_command", {"argv": ["ls"]}),
        ("custom_tool", {}),
    ]:
        assert not is_read_only_tool_call(name, args), (name, args)


# --- loop execution -----------------------------------------------------------

def test_packed_read_only_executes_in_parallel_with_ordered_receipts():
    barrier = threading.Barrier(4, timeout=5)
    record = []

    def execute(name, args, **_kw):
        # Proof of concurrency: all four must be in flight together.
        barrier.wait()
        record.append(args["arguments"]["path"])
        return ToolResult(success=True,
                          output=f"content of {args['arguments']['path']}")

    calls = [_read(f"{c}.py") for c in "abcd"]
    loop = _FakeLoop([_pack_text(calls), "done"], execute)
    events, final, messages = _run(loop)
    assert final == "done"
    assert sorted(record) == ["a.py", "b.py", "c.py", "d.py"]
    started = [e for e in events if isinstance(e, ToolStarted)]
    completed = [e for e in events if isinstance(e, ToolCompleted)]
    assert [e.args["arguments"]["path"] for e in started] == [
        "a.py", "b.py", "c.py", "d.py"]
    assert len(completed) == 4
    assert len({e.call_id for e in completed}) == 4  # own receipt each
    host = [m["content"] for m in messages if "HOST_STATUS" in m["content"]]
    assert [next(c for c in "abcd" if f"content of {c}.py" in h)
            for h in host] == list("abcd")  # deterministic pack order


def test_pack_with_mutation_rejected_whole_nothing_executes():
    record = []
    calls = [_read("a.py"),
             ("kitt_runtime", {"operation": "repo.write_file",
                               "arguments": {"path": "a.py", "content": "x"}})]
    loop = _FakeLoop([_pack_text(calls), "recovered"], _ok_execute(record))
    events, final, messages = _run(loop)
    assert record == []  # neither the read nor the mutation ran
    assert final == "recovered"
    rejection = messages[2]["content"]
    assert "no host action was executed" in rejection
    assert "repo.write_file" in rejection
    assert "alone" in rejection


def test_pack_with_unknown_operation_rejected_whole():
    record = []
    calls = [_read("a.py"),
             ("kitt_runtime", {"operation": "evil.run", "arguments": {}})]
    loop = _FakeLoop([_pack_text(calls), "recovered"], _ok_execute(record))
    _events, final, _messages = _run(loop)
    assert record == []
    assert final == "recovered"


def test_packed_approval_is_individual_and_not_executed():
    record = []

    def execute(name, args, **_kw):
        record.append(args["arguments"]["path"])
        if args["arguments"]["path"] == "b.py":
            return ToolResult(
                success=False, output="",
                error="requires explicit user confirmation",
                requires_approval=True)
        return ToolResult(success=True, output="ok")

    loop = _FakeLoop(
        [_pack_text([_read("a.py"), _read("b.py")]), "done"], execute)
    events, final, messages = _run(loop)
    assert final == "done"
    assert sorted(record) == ["a.py", "b.py"]  # policy checked per action
    assert not [e for e in events if isinstance(e, TurnBlocked)]
    host = [m["content"] for m in messages if "HOST_STATUS" in m["content"]]
    assert "was not executed" in host[1]
    assert "Re-issue it alone" in host[1]


def test_packed_policy_denial_recorded_per_action():
    def execute(name, args, **_kw):
        if args["arguments"]["path"] == "b.py":
            return ToolResult(
                success=False, output="",
                error="Execution denied by PolicyEngine for tool 'kitt_runtime'.")
        return ToolResult(success=True, output="ok")

    loop = _FakeLoop(
        [_pack_text([_read("a.py"), _read("b.py")]), "done"], execute)
    _events, final, messages = _run(loop)
    assert final == "done"
    host = [m["content"] for m in messages if "HOST_STATUS" in m["content"]]
    assert "HOST_STATUS: success" in host[0]
    assert "HOST_STATUS: error" in host[1]


def test_packed_output_caps_split_aggregate_budget():
    def execute(name, args, **_kw):
        return ToolResult(success=True, output="x" * 100_000)

    calls = [_read(f"{c}.py") for c in "abcd"]
    loop = _FakeLoop([_pack_text(calls), "done"], execute)
    _events, _final, messages = _run(loop)
    host = [m["content"] for m in messages if "HOST_STATUS" in m["content"]]
    aggregate = min(loop.config.max_tool_output_chars, (16384 // 8) * 4)
    per_action = max(256, aggregate // 4)
    for content in host:
        assert content.count("x") <= per_action
        assert "truncated to its share" in content
    assert sum(c.count("x") for c in host) <= aggregate


def test_pack_counts_each_action_against_tool_budget():
    record = []
    loop = _FakeLoop(
        [_pack_text([_read("a.py"), _read("b.py")]), "done"],
        _ok_execute(record))
    import dataclasses
    loop.config = dataclasses.replace(
        loop.config, max_tool_calls_per_turn=1)
    events, final, _messages = _run(loop)
    assert record == []
    assert final is None
    assert [e for e in events if isinstance(e, TurnBlocked)]


# --- routes -------------------------------------------------------------------

def test_constrained_bridge_packs_and_rejects_final_mix():
    bridge = bridge_from_action_envelope(json.dumps({"actions": [
        {"operation": "repo.read", "arguments": {"path": "a.py"}},
        {"operation": "repo.list", "arguments": {"path": "src"}},
    ]}))
    assert parse_tool_calls(bridge, explicit_only=True) == [
        _read("a.py"),
        ("kitt_runtime", {"operation": "repo.list",
                          "arguments": {"path": "src"}}),
    ]
    with pytest.raises(ProviderRecoverableError):
        bridge_from_action_envelope(json.dumps({"actions": [
            {"operation": "repo.read", "arguments": {}},
            {"operation": "final_response",
             "arguments": {"content": "done"}},
        ]}))
    with pytest.raises(ProviderRecoverableError):
        bridge_from_action_envelope(json.dumps({"actions": [
            {"operation": "repo.read", "arguments": {}}] * 5}))


def test_schema_and_grammar_routes_generate_packed_envelope():
    profile = ModelProfile(backend="ollama", model="mock:7b",
                           base_url="http://localhost:11434",
                           context_window=16384, supports_json=True,
                           wire_format="json")
    route = select_action_route(profile, [{"name": "kitt_runtime"}])
    assert route.kind == "schema"
    actions = route.schema["properties"]["actions"]
    assert actions["minItems"] == 1 and actions["maxItems"] == 4
    grammar = action_envelope_grammar(max_actions=4)
    assert '\\"actions\\"' in grammar
    assert "max 4" in STRUCTURED_ACTION_GUIDANCE
    assert "mutations alone" in STRUCTURED_ACTION_GUIDANCE


def test_native_ollama_bridge_accepts_pack_rejects_over_bound():
    def call(path):
        return {"function": {"name": "kitt_runtime", "arguments": {
            "operation": "repo.read", "arguments": {"path": path}}}}

    bridge = _bridge_from_tool_calls(
        [call("a.py"), call("b.py")], {"kitt_runtime"})
    assert parse_tool_calls(bridge, explicit_only=True) == [
        _read("a.py"), _read("b.py")]
    with pytest.raises(ProviderRecoverableError):
        _bridge_from_tool_calls([call(f"{i}.py") for i in range(5)],
                                {"kitt_runtime"})
    with pytest.raises(Exception):
        _bridge_from_tool_calls(
            [{"function": {"name": "evil", "arguments": {}}}],
            {"kitt_runtime"})


def test_packed_history_round_trips_to_native_tool_messages():
    from kitt.adapters.providers.tool_messages import (
        normalize_native_tool_messages,
        normalize_ollama_tool_messages,
    )

    pack = _pack_text([_read("a.py"), _read("b.py")])
    messages = [
        {"role": "assistant", "content": pack},
        {"role": "user", "content":
            "[HOST — not the user]\nkitt_runtime result from the host.\nA"},
        {"role": "user", "content":
            "[HOST — not the user]\nkitt_runtime result from the host.\nB"},
    ]
    native = normalize_native_tool_messages(messages)
    assert [c["id"] for c in native[0]["tool_calls"]] == ["call_0", "call_1"]
    assert [m["tool_call_id"] for m in native[1:]] == ["call_0", "call_1"]
    ollama = normalize_ollama_tool_messages(messages)
    assert len(ollama[0]["tool_calls"]) == 2
    assert [m["role"] for m in ollama[1:]] == ["tool", "tool"]
