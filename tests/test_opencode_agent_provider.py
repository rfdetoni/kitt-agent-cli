import base64
import json
from unittest.mock import Mock, patch

import pytest

from kitt.llm.domain import ProviderAuthError, ProviderCapabilityError, ProviderDiscoveryStatus, ProviderProtocolError
from kitt.llm.providers.base import LLMRequest
from kitt.llm.providers.opencode_agent import OpenCodeAgentAdapter
from kitt.llm.registry import ProviderRegistry


def _response(payload):
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.return_value = json.dumps(payload).encode()
    return response


def test_registry_supports_opencode():
    registry = ProviderRegistry()
    assert isinstance(registry.get_adapter_for_protocol("opencode-agent"), OpenCodeAgentAdapter)


def test_stateless_generation_with_server_auth_and_usage():
    usage = Mock()
    with patch("kitt.llm.providers.opencode_agent.secure_urlopen", return_value=_response({
        "data": {"text": "answer", "tokens": {"input": 3, "output": 2}}
    })) as send:
        result = list(OpenCodeAgentAdapter().stream(LLMRequest(
            model="example/model", messages=[{"role": "user", "content": "Hello"}],
            api_key="test-password", usage_callback=usage,
        )))
    assert result == ["answer"]
    request = send.call_args.args[0]
    assert request.full_url == "http://127.0.0.1:4096/api/experimental/generate/text"
    assert request.get_header("Authorization") == "Basic " + base64.b64encode(b"opencode:test-password").decode()
    assert json.loads(request.data)["model"] == {"providerID": "example", "id": "model"}
    assert send.call_args.kwargs["local_only"] is True
    usage.assert_called_once_with({"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5})


def test_rejects_external_endpoint_and_tools_without_dispatch():
    adapter = OpenCodeAgentAdapter()
    with patch("kitt.llm.providers.opencode_agent.secure_urlopen") as send:
        with pytest.raises(ProviderAuthError):
            list(adapter.stream(LLMRequest(model="p/m", messages=[], api_key="secret", base_url="https://example.com")))
        with pytest.raises(ProviderCapabilityError):
            list(adapter.stream(LLMRequest(model="p/m", messages=[], tool_definitions=[{"name": "shell"}])))
        send.assert_not_called()


def test_discovery_no_fabricated_capabilities_and_no_replay():
    adapter = OpenCodeAgentAdapter()
    with patch("kitt.llm.providers.opencode_agent.secure_urlopen", return_value=_response({
        "data": [{"providerID": "example", "id": "model"}]
    })):
        models = adapter.list_models(api_key="password")
    assert models.status == ProviderDiscoveryStatus.SUCCESS
    assert models.models[0].id == "example/model"
    assert not models.models[0].supports_tools
    with patch("kitt.llm.providers.opencode_agent.secure_urlopen", side_effect=TimeoutError) as send:
        with pytest.raises(ProviderProtocolError, match="not replayed"):
            list(adapter.stream(LLMRequest(model="p/m", messages=[], api_key="password")))
        send.assert_called_once()
