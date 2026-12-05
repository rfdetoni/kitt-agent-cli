from types import SimpleNamespace
from unittest.mock import patch
from kitt.core.runtime_config import RuntimeConfig
from kitt.context_filter.semantic_filter import SemanticFilter

def test_economy_env_switch(monkeypatch):
    monkeypatch.setenv("KITT_ECONOMY", "1")
    assert RuntimeConfig.from_env().economy_mode is True
    monkeypatch.setenv("KITT_ECONOMY", "0")
    assert RuntimeConfig.from_env().economy_mode is False

def test_deterministic_planner_does_not_call_model():
    from unittest.mock import Mock
    profile = SimpleNamespace(backend="openai",protocol="openai-responses")
    model = Mock()
    result = SemanticFilter(profile,model).filter_and_plan("Create a Python module that validates email addresses",deterministic_only=True)
    assert result.source == "DETERMINISTIC_BYPASS"
    assert model.mock_calls == []
