from unittest.mock import patch
import pytest

from kitt.llm.domain import ProviderAuthError, ProviderCapabilityError, ProviderProtocolError
from kitt.llm.providers.acp_agent import ACPAgentAdapter, _command, _models, _update, _environment
from kitt.llm.providers.base import LLMRequest


def test_acp_disabled_by_default(monkeypatch):
    monkeypatch.delenv("KITT_EXTERNAL_AGENT_DELEGATION", raising=False)
    with pytest.raises(ProviderAuthError):
        _command("antigravity-acp")


def test_acp_fixed_command(monkeypatch):
    monkeypatch.setenv("KITT_EXTERNAL_AGENT_DELEGATION", "antigravity-acp")
    with patch("kitt.llm.providers.acp_agent.shutil.which", return_value="/opt/agy.exe"):
        assert _command("antigravity-acp")[-1] == "acp"
        with pytest.raises(ProviderAuthError):
            _command("copilot-acp")


def test_acp_validates_updates():
    params = {"sessionId": "s", "update": {"sessionUpdate": "agent_message_chunk",
              "content": {"type": "text", "text": "hello"}}}
    assert list(_update("s", params)) == ["hello"]
    with pytest.raises(ProviderProtocolError):
        list(_update("other", params))
    with pytest.raises(ProviderProtocolError):
        list(_update("s", {"sessionId": "s", "update": {"sessionUpdate": "tool_call"}}))


def test_acp_model_catalog():
    assert _models({"models": {"availableModels": [{"modelId": "m"}, {"modelId": 42}]}}) == [{"modelId": "m"}]


def test_acp_no_ambient_provider_keys(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "example-secret")
    monkeypatch.setenv("GEMINI_API_KEY", "example-secret")
    assert "OPENAI_API_KEY" not in _environment()
    assert "GEMINI_API_KEY" not in _environment()


def test_acp_rejects_tools_before_launch():
    with patch("kitt.llm.providers.acp_agent._command") as command:
        with pytest.raises(ProviderCapabilityError):
            list(ACPAgentAdapter("antigravity-acp").stream(
                LLMRequest(model="default", messages=[], tool_definitions=[{"name": "shell"}])))
        command.assert_not_called()
