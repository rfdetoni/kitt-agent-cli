import sys
from unittest.mock import patch
import pytest

from kitt.llm.domain import ProviderAuthError, ProviderProtocolError
from kitt.llm.providers.base import LLMRequest
from kitt.llm.providers.acp_agent import _command
from kitt.llm.providers.codex_app_server import CodexAppServerAdapter, _event


def test_custom_acp_requires_local_opt_in(monkeypatch):
    monkeypatch.delenv("KITT_EXTERNAL_AGENT_DELEGATION", raising=False)
    with pytest.raises(ProviderAuthError):
        _command("custom-acp")
    monkeypatch.setenv("KITT_EXTERNAL_AGENT_DELEGATION", "custom-acp")
    monkeypatch.setenv("KITT_CUSTOM_ACP_EXECUTABLE", sys.executable)
    monkeypatch.setenv("KITT_CUSTOM_ACP_ARGS", '["-u"]')
    assert _command("custom-acp") == [sys.executable, "-u"]


def test_codex_rejects_foreign_turn_and_tool_events():
    with pytest.raises(ProviderProtocolError):
        _event(None, "t", "v", {"method": "item/agentMessage/delta",
                              "params": {"threadId": "other", "turnId": "v", "delta": "x"}})
    with pytest.raises(ProviderProtocolError):
        _event(None, "t", "v", {"method": "item/started",
                              "params": {"threadId": "t", "turnId": "v", "item": {"type": "commandExecution"}}})


def test_codex_app_server_subprocess(tmp_path):
    script = tmp_path / "fake_codex.py"
    script.write_text("""import json, sys
def send(obj):
    print(json.dumps(obj), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    assert "jsonrpc" not in req
    method = req["method"]
    if method == "initialized":
        continue
    elif method == "initialize":
        result = {}
    elif method == "account/read":
        result = {"account": {"type": "chatgpt"}}
    elif method == "model/list":
        result = {"data": [{"model": "m", "displayName": "M"}]}
    elif method == "thread/start":
        assert req["params"]["ephemeral"] is True
        result = {"thread": {"id": "t", "ephemeral": True}}
    elif method == "turn/start":
        send({"method": "item/agentMessage/delta", "params": {"threadId": "t", "turnId": "v", "delta": "hello"}})
        send({"id": req["id"], "result": {"turn": {"id": "v"}}})
        send({"method": "item/agentMessage/delta", "params": {"threadId": "t", "turnId": "v", "delta": " world"}})
        send({"method": "turn/completed", "params": {"threadId": "t", "turn": {"id": "v", "status": "completed"}}})
        continue
    send({"id": req["id"], "result": result})
""", encoding="utf-8")
    with patch("kitt.llm.providers.codex_app_server._command", return_value=[sys.executable, str(script)]):
        adapter = CodexAppServerAdapter()
        assert [m.id for m in adapter.list_models().models] == ["m"]
        assert list(adapter.stream(LLMRequest(model="m", messages=[{"role": "user", "content": "hi"}], timeout_seconds=5))) == ["hello", " world"]
