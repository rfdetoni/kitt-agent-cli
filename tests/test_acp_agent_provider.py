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


def test_acp_real_subprocess_roundtrip(tmp_path):
    import sys
    script = tmp_path / "fake_agent.py"
    script.write_text("""import json, sys
def send(obj):
    print(json.dumps(dict(jsonrpc="2.0", **obj)), flush=True)
for line in sys.stdin:
    q = json.loads(line)
    method = q.get("method")
    if method == "initialize":
        send(dict(id=q["id"], result={"protocolVersion": 1}))
    elif method == "session/new":
        send(dict(id=q["id"], result={"sessionId": "s", "models": {"availableModels": [{"modelId": "m"}]}}))
    elif method == "session/set_model":
        assert q["params"]["modelId"] == "m"
        send(dict(id=q["id"], result={}))
    elif method == "session/prompt":
        send(dict(id="permission", method="session/request_permission", params={}))
        reply = json.loads(sys.stdin.readline())
        assert reply["result"]["outcome"]["outcome"] == "cancelled"
        for word in ["hello", " world"]:
            send(dict(method="session/update", params={"sessionId": "s", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": word}}}))
        send(dict(id=q["id"], result={"stopReason": "end_turn"}))
""", encoding="utf-8")
    with patch("kitt.llm.providers.acp_agent._command", return_value=[sys.executable, str(script)]):
        adapter = ACPAgentAdapter("antigravity-acp")
        assert [m.id for m in adapter.list_models(timeout=5).models] == ["m"]
        assert list(adapter.stream(LLMRequest(model="m", messages=[{"role": "user", "content": "hi"}], timeout_seconds=5))) == ["hello", " world"]


def test_external_profiles_advertise_no_native_tools():
    from kitt.domain.entities import ModelProfile
    from kitt.llm.client import LLMClient
    from kitt.llm.providers.acp_agent import ACP_PROVIDERS
    for backend in [*ACP_PROVIDERS, "codex-cli", "codex-app-server", "opencode-agent", "google-vertex-adc"]:
        with LLMClient(ModelProfile(backend=backend, model="default", supports_tools=True, supports_json=True)) as client:
            assert not client.capabilities.supports_native_tools
            assert not client.capabilities.supports_json
            assert client.retry_policy.config.max_retries == 0
