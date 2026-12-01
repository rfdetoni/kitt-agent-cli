from unittest.mock import Mock, patch
import json
import pytest

from kitt.llm.chatgpt_plan_auth import _token_record
from kitt.llm.domain import ProviderAuthError, ProviderCapabilityError, ProviderProtocolError, ProviderDiscoveryStatus
from kitt.llm.providers.base import LLMRequest
from kitt.llm.providers.chatgpt_plan import ChatGPTPlanAdapter
from kitt.llm.providers.codex_cli import CodexCliAdapter


def test_plan_requires_granted_scope():
    with pytest.raises(ProviderAuthError):
        _token_record({"access_token": "a", "refresh_token": "r", "scope": "openid",
                       "expires_in": 300, "token_type": "Bearer"})


def test_plan_exact_endpoint_and_completed_stream():
    response = Mock()
    response.__enter__ = Mock(return_value=[
        b'data: {"type":"response.output_text.delta","delta":"hello"}',
        b'data: {"type":"response.completed","response":{"status":"completed"}}',
    ])
    response.__exit__ = Mock(return_value=False)
    with patch("kitt.llm.providers.chatgpt_plan.access_token", return_value="oauth"), patch(
            "kitt.llm.providers.chatgpt_plan.secure_urlopen", return_value=response) as send:
        assert list(ChatGPTPlanAdapter().stream(LLMRequest(
            model="m", messages=[{"role":"system","content":"s"},{"role":"user","content":"u"}],
        ))) == ["hello"]
    req = send.call_args.args[0]
    body = json.loads(req.data)
    assert req.full_url == "https://api.openai.com/v1/responses"
    assert body["store"] is False and body["stream"] is True
    assert "temperature" not in body and "max_output_tokens" not in body
    assert body["input"][0]["role"] == "developer"


def test_plan_rejects_wrong_origin_and_tools():
    with patch("kitt.llm.providers.chatgpt_plan.access_token") as token:
        with pytest.raises(ProviderAuthError):
            list(ChatGPTPlanAdapter().stream(LLMRequest(model="m", messages=[], base_url="https://example.com")))
        with pytest.raises(ProviderCapabilityError):
            list(ChatGPTPlanAdapter().stream(LLMRequest(model="m", messages=[], tool_definitions=[{"name":"shell"}])))
        token.assert_not_called()


def test_codex_requires_existing_login_and_no_native_tools():
    adapter = CodexCliAdapter()
    with patch("kitt.llm.providers.codex_cli._binary", return_value="/codex"), patch(
            "kitt.llm.providers.codex_cli._logged_in", return_value=False), patch(
            "kitt.llm.providers.codex_cli.subprocess.Popen") as start:
        assert adapter.list_models().status == ProviderDiscoveryStatus.AUTH_REQUIRED
        with pytest.raises(ProviderAuthError):
            list(adapter.stream(LLMRequest(model="default", messages=[])))
        with pytest.raises(ProviderCapabilityError):
            list(adapter.stream(LLMRequest(model="default", messages=[], tool_definitions=[{"name":"shell"}])))
        start.assert_not_called()
