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
