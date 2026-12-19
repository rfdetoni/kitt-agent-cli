from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from kitt.context_filter.decision import Decision, DecisionCache, parse_decision, select_profile
from kitt.context_filter.semantic_filter import SemanticFilter
from kitt.core.execution_budget import ExecutionBudgetExceeded, ExecutionBudgetLedger
from kitt.domain.entities import ModelProfile, RouterConfig
from kitt.interface.tui.model_commands import handle_model_command
from kitt_protocol import ExecutionBudget


@pytest.fixture
def profiles():
    return ModelProfile("ollama", "executor"), ModelProfile("ollama", "advisor")


@pytest.mark.parametrize("raw", [
    '{}', '{"intent":"ASK","scope":"target","tool":"shell"}',
    '{"intent":"ASK","intent":"DEBUG","scope":"target"}',
    '{"intent":"ATTACK","scope":"target"}', '{"intent":"ASK","scope":"all"}',
    'not json', '[]', 'x' * 513,
])
def test_schema_rejects_invalid(raw):
    with pytest.raises(ValueError):
        parse_decision(raw)


def test_select_profile_respects_off_dedication_and_privacy(profiles):
    execute, advisor = profiles
    router = SimpleNamespace(config=RouterConfig(
        profiles={"decision": advisor}, routing={"decision": "auto"}))
    config = SimpleNamespace(privacy_mode="offline", decision_mode="auto")
    compact, selected = select_profile(router, config, execute, execute)
    assert compact and selected.model == advisor.model
    assert selected.max_output_tokens == 96 and selected.think is False
    assert not selected.supports_tools and selected.request_timeout_seconds <= 12
    router.config.routing["decision"] = "off"
    assert select_profile(router, config, advisor, execute) == (True, None)
    router.config.routing["decision"] = "auto"
    router.config.profiles["decision"] = execute
    assert select_profile(router, config, advisor, execute) == (True, None)
    router.config.profiles["decision"] = replace(advisor, backend="kitt-inference",
        base_url="http://192.168.1.2:8080")
    assert select_profile(router, config, execute, execute) == (True, None)


def test_decision_cache_is_session_scoped(profiles):
    _, advisor = profiles
    cache = DecisionCache(capacity=1)
    key = cache.key(advisor, "one", "request")
    other = cache.key(advisor, "two", "request")
    cache.put(key, Decision("REVIEW", "related"))
    assert cache.get(key).graph_hops == 2
    assert cache.get(other) is None
    cache.put(other, Decision("ASK", "target"))
    assert cache.get(key) is None


def test_compact_filter_bypass_and_cache(monkeypatch, profiles):
    _, advisor = profiles
    client = Mock()
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)
    def respond(messages, **kwargs):
        kwargs["attempt_callback"](0)
        return '{"intent":"REVIEW","scope":"cross_module"}'
    client.chat.side_effect = respond
    factory = Mock(return_value=client)
    monkeypatch.setattr("kitt.context_filter.semantic_filter.LLMClient", factory)
    filter = SemanticFilter(advisor)
    assert filter.compact_filter("oi", decision_profile=advisor).source == "DETERMINISTIC_BYPASS"
    factory.assert_not_called()
    prompt = "A integração com o gateway apresenta comportamento estranho ao alternar sessões"
    cache = DecisionCache()
    callback = Mock()
    result = filter.compact_filter(prompt, decision_profile=advisor, cache=cache,
                                   session_key="chat", attempt_callback=callback)
    assert result.source == "DECISION"
    assert result.task.original_prompt == prompt
    assert result.plan.graph_hops == 3
    callback.assert_called_once_with(0)
    assert filter.compact_filter(prompt, decision_profile=advisor, cache=cache,
                                 session_key="chat").source == "DECISION_CACHE"
    assert client.chat.call_count == 1
    client.chat.side_effect = RuntimeError("unavailable")
    assert filter.compact_filter(prompt, decision_profile=advisor, cache=cache,
                                 session_key="other").source == "DECISION_FALLBACK"


def test_ledger_keeps_principal_call():
    ledger = ExecutionBudgetLedger(ExecutionBudget(
        max_model_calls=1, max_input_tokens=5000, max_output_tokens=5000,
        max_total_tokens=10000, max_cost=1, max_duration_ms=10000,
        max_tool_calls=20, max_subagents=0))
    with pytest.raises(ExecutionBudgetExceeded):
        ledger.reserve_model_call(stage="classifier", keep_calls=1)
    ledger.reserve_model_call(stage="execution")
    assert ledger.model_calls == 1


@pytest.mark.asyncio
async def test_local_mode_commands_preserve_proxy_config():
    router = SimpleNamespace(config=RouterConfig(), save_config=Mock())
    app = SimpleNamespace(runtime=SimpleNamespace(processor=SimpleNamespace(router=router)),
        state=SimpleNamespace(workspace_path="/tmp"), _run_blocking=AsyncMock(),
        _ensure_daemon_management=AsyncMock(return_value=False), _show_result=Mock(),
        _set_model_role=AsyncMock())
    await handle_model_command(app, "decision off")
    assert router.config.routing["decision"] == "off"
    await handle_model_command(app, "decision local auto")
    assert router.config.routing["decision"] == "auto"
    await handle_model_command(app, "decision local ollama tiny")
    app._set_model_role.assert_awaited_once_with("decision", "tiny", "ollama", None)

def test_router_persists_decision_setting_and_profile(tmp_path, profiles):
    from kitt.router.router import TaskRouter

    _, advisor = profiles
    router = TaskRouter(str(tmp_path))
    router.config.profiles["decision"] = advisor
    router.config.routing["decision"] = "off"
    router.save_config(str(tmp_path))
    loaded = TaskRouter(str(tmp_path))
    assert loaded.config.routing["decision"] == "off"
    assert loaded.config.profiles["decision"].model == advisor.model
    loaded.config.routing["decision"] = "auto"
    loaded.save_config(str(tmp_path))
    assert TaskRouter(str(tmp_path)).config.routing["decision"] == "auto"


def test_ledger_preserves_token_headroom():
    ledger = ExecutionBudgetLedger(ExecutionBudget(
        max_model_calls=2, max_input_tokens=100, max_output_tokens=100,
        max_total_tokens=150, max_cost=1, max_duration_ms=10000,
        max_tool_calls=20, max_subagents=0))
    with pytest.raises(ExecutionBudgetExceeded):
        ledger.reserve_model_call(input_tokens=80, keep_calls=1, keep_input_tokens=50,
                                  keep_output_tokens=96)
    assert ledger.model_calls == 0


def test_trained_scope_is_bounded_and_abstains():
    from kitt.context_filter.decision import learned_scope
    assert learned_scope("múltiplos módulos vários serviços arquitetura sistema inteiro") == "cross_module"
    assert learned_scope("hello") is None
    profile = ModelProfile("ollama", "tiny")
    result = SemanticFilter(profile).compact_filter(
        "Explique múltiplos módulos vários serviços arquitetura sistema inteiro")
    assert result.task.intent == "ASK"
    assert result.plan.graph_hops == 3
    assert "write_file" not in result.plan.enabled_tools


def test_escalation_respects_privacy_and_budget(tmp_path):
    from kitt.core.execution_request import ExecutionRequest
    from kitt.core.turn_command import TurnCommand
    from kitt.domain.local_model import capabilities_for_profile
    from kitt.router.escalation import eligible_escalation
    from kitt.router.policy import RoutingPolicy
    small = ModelProfile("ollama", "tiny", supports_tools=True, context_window=8192)
    big = replace(small, model="larger", context_window=32768)
    config = RouterConfig(profiles={"execute": small, "escalation": big},
                          routing={"decision-escalation": "escalation"})
    cmd = TurnCommand(conversation_id="c", prompt="Explique o comportamento do serviço")
    budget = ExecutionBudgetLedger(ExecutionBudget(2, 5000, 5000, 10000, 1, 10000, 20, 0))
    proc = SimpleNamespace(config=SimpleNamespace(privacy_mode="offline", decision_mode="auto"),
        router=SimpleNamespace(config=config), routing_policy=RoutingPolicy(),
        _routing_capabilities=lambda: {name: capabilities_for_profile(p, profile_name=name)
                                      for name, p in config.profiles.items()},
        execution_budgets={cmd.turn_id: budget})
    request = ExecutionRequest("system", [{"role": "user", "content": cmd.prompt}], [])
    assert eligible_escalation(proc, cmd, small, request)[0] == "escalation"
    config.routing["decision"] = "off"
    assert eligible_escalation(proc, cmd, small, request) is None
    config.routing["decision"] = "auto"
    config.profiles["escalation"] = replace(big, backend="kitt-inference", base_url="http://192.168.1.2:8080")
    assert eligible_escalation(proc, cmd, small, request) is None
    config.profiles["escalation"] = big
    budget.reserve_model_call()
    budget.reserve_model_call()
    assert eligible_escalation(proc, cmd, small, request) is None


def test_completion_handoff_keeps_receipts_and_single_switch(tmp_path, monkeypatch):
    from kitt.core.completion_guard import run_completion_guard
    from kitt.core.execution_request import ExecutionRequest
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_events import ModelSelected, TurnBlocked
    from kitt.domain.entities import SemanticTask
    old = ModelProfile("ollama", "tiny")
    new = replace(old, model="larger")
    cmd = TurnCommand(conversation_id="c", prompt="Explique o código")
    request = ExecutionRequest("system", [{"role": "user", "content": cmd.prompt}], ["read_file"])
    receipt = {"role": "user", "content": "host-confirmed read receipt"}
    new_client = Mock()
    processor = SimpleNamespace(session_state=SimpleNamespace(last_task=SemanticTask(cmd.prompt, intent="ASK")),
        _execution_message_snapshots={cmd.turn_id: [*request.messages, receipt]},
        model_client_factory=Mock(return_value=new_client))
    monkeypatch.setattr("kitt.router.escalation.eligible_escalation", lambda *a, **kw: ("escalation", new))
    calls = []
    def loop(cmd, req, profile, client, *_args, **_kwargs):
        calls.append((req, profile, client))
        yield TurnBlocked(reason="No progress: repeated unchanged host outcomes"), None, None
    events = list(run_completion_guard(processor, SimpleNamespace(root_path=tmp_path), loop, cmd,
        request, old, Mock(), "ws", SimpleNamespace(principal_type="USER")))
    assert len(calls) == 2
    assert calls[1][0].system_prompt == request.system_prompt
    assert calls[1][0].enabled_tools == request.enabled_tools
    assert receipt in calls[1][0].messages
    assert sum(isinstance(e, ModelSelected) for e, _, _ in events) == 1
    assert isinstance(events[-1][0], TurnBlocked)
    new_client.close.assert_called_once()


def test_inference_advisor_registry_closes_only_its_resources():
    cache = DecisionCache()
    adapter = Mock()
    cache._inference_registry = Mock()
    cache._inference_registry.get_adapter_for_protocol.return_value = adapter
    cache.close()
    adapter.close.assert_called_once()


def test_handoff_blocks_replay_of_completed_write(tmp_path, monkeypatch):
    from kitt.core.completion_guard import run_completion_guard
    from kitt.core.execution_request import ExecutionRequest
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_events import ToolStarted, ToolCompleted, TurnBlocked
    from kitt.domain.entities import SemanticTask
    old = ModelProfile("ollama", "tiny")
    new = replace(old, model="larger")
    cmd = TurnCommand(conversation_id="c", prompt="Implemente a função em arquivo")
    request = ExecutionRequest("system", [{"role": "user", "content": cmd.prompt}], ["write_file"])
    processor = SimpleNamespace(session_state=SimpleNamespace(last_task=SemanticTask(cmd.prompt, intent="IMPLEMENT")),
        _execution_message_snapshots={cmd.turn_id: list(request.messages)},
        model_client_factory=Mock(return_value=Mock()))
    monkeypatch.setattr("kitt.router.escalation.eligible_escalation", lambda *a, **kw: ("escalation", new))
    executed = []
    args = {"path": "file.py", "content": "def f(): pass"}
    def loop(cmd, req, profile, client, *_args, **_kwargs):
        yield ToolStarted(tool_name="write_file", args=args, call_id=profile.model), None, None
        executed.append(profile.model)
        yield ToolCompleted(tool_name="write_file", success=True, call_id=profile.model), None, None
        yield TurnBlocked(reason="No progress: repeated unchanged host outcomes"), None, None
    events = list(run_completion_guard(processor, SimpleNamespace(root_path=tmp_path), loop, cmd,
        request, old, Mock(), "ws", SimpleNamespace(principal_type="USER")))
    assert executed == ["tiny"]
    assert "repeated completed mutation" in events[-1][0].reason
