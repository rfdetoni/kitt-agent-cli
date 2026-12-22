from io import BytesIO
import json
from unittest.mock import Mock

import pytest

from kitt.adapters.providers.backends import neuralsplice
from kitt.adapters.providers.failover import FailoverLLMClient
from kitt.adapters.providers.registry import ProviderRegistry
from kitt.domain.entities import ModelProfile
from kitt.domain.local_model import is_local_profile
from kitt.domain.providers import LLMRequest, ProviderAuthError


URL = "http://127.0.0.1:18092/v1"


@pytest.mark.parametrize("url", [
    "https://example.org/v1", "http://localhost:18092",
    "http://127.0.0.1:18092/v1?x=y", "http://169.254.169.254:v1",
    "http://169.254.170.1:8080", "http://a:b@127.0.0.1:18092",
])
def test_reject_nonliteral_or_unsafe_origin(url):
    with pytest.raises(ProviderAuthError):
        neuralsplice.neuralsplice_origin(url)


def test_discovery_only_same_origin_and_optional_oecp(monkeypatch, tmp_path):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "state"))
    calls = []
    def response(req, **kwargs):
        calls.append(req.full_url)
        assert kwargs["local_only"] is True
        if req.full_url.endswith("/models"):
            return BytesIO(json.dumps({"data": [{"id": "tiny"}]}).encode())
        return BytesIO(json.dumps({"oecp_version": "1.0", "models": [
            {"model_id": "other", "max_context": 99999},
            {"model_id": "tiny", "max_context": 4096, "features": {"verify_batch": "supported"}},
        ]}).encode())
    monkeypatch.setattr(neuralsplice, "secure_urlopen", response)
    adapter = ProviderRegistry().get_adapter_for_provider("neuralsplice")
    result = adapter.list_models(URL)
    assert calls == [URL + "/models", URL.removesuffix("/v1") + "/.well-known/oecp"]
    model = result.models[0]
    assert model.context_window == 4096
    assert model.capabilities == ("oecp-discovery",)
    assert not model.supports_tools and not model.supports_grammar


def test_failover_preserves_selected_gateway_and_lan_opt_in():
    lan = ModelProfile(backend="neuralsplice", protocol="neuralsplice", model="tiny",
                       base_url="http://192.168.1.2:18092/v1")
    assert not is_local_profile(lan)
    lan.trust_local_network = True
    assert is_local_profile(lan)
    wrapper = FailoverLLMClient(Mock(), lan, [Mock()])
    assert wrapper._candidates() == [lan]


def test_stream_no_slot_probe_or_engine_flags(monkeypatch):
    calls = []
    class Response(BytesIO):
        headers = {"Content-Type": "text/event-stream"}
    def response(req, **kwargs):
        payload = json.loads(req.data)
        calls.append(req.full_url)
        assert kwargs["local_only"] is True
        assert payload["model"] == "tiny"
        assert payload["messages"] == [{"role": "user", "content": "hello"}]
        assert not {"id_slot", "cache_prompt", "chat_template_kwargs", "prompt_cache_key"} & payload.keys()
        return Response(b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
    monkeypatch.setattr(neuralsplice, "secure_urlopen", response)
    adapter = neuralsplice.NeuralSpliceAdapter()
    result = list(adapter.stream(LLMRequest(model="tiny", messages=[{"role":"user", "content":"hello"}],
                        base_url=URL, conversation_key="opaque", prompt_cache_key="key", think=False)))
    assert calls == [URL + "/chat/completions"]
    assert any("ok" in chunk for chunk in result)


def test_client_requires_explicit_lan_opt_in_before_credentials(monkeypatch):
    from kitt.adapters.providers.client import LLMClient
    resolve = Mock()
    monkeypatch.setattr("kitt.adapters.providers.client.resolve_endpoint_credential", resolve)
    profile = ModelProfile(backend="neuralsplice", protocol="neuralsplice", model="tiny",
                           base_url="http://192.168.1.2:18092/v1")
    with pytest.raises(ProviderAuthError, match="opted-in"):
        list(LLMClient(profile).chat_stream([{"role": "user", "content": "test"}]))
    resolve.assert_not_called()


def test_client_uses_explicit_gateway_and_no_extra_warm_requests(monkeypatch, tmp_path):
    from kitt.adapters.providers.client import LLMClient
    from kitt.adapters.providers.endpoint_security import ProviderEndpointTrustStore
    policy = ProviderEndpointTrustStore(tmp_path / "state" / "trust.json")
    policy.trust("neuralsplice", URL)
    profile = ModelProfile(backend="neuralsplice", protocol="neuralsplice", model="tiny", base_url=URL)
    sends = []
    def send(req, **opts):
        sends.append(req.full_url)
        return BytesIO(b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
    monkeypatch.setattr(neuralsplice, "secure_urlopen", send)
    client = LLMClient(profile, endpoint_policy=policy)
    assert client.warm_session_cache()["warmed"] is False
    list(client.chat_stream([{"role": "user", "content": "test"}]))
    assert sends == [URL + "/chat/completions"]


def test_discovery_absent_oecp_does_not_invent_window(monkeypatch):
    import urllib.error
    def response(req, **kwargs):
        if req.full_url.endswith("/models"):
            return BytesIO(b'{"data":[{"id":"tiny"}]}')
        raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, None)
    monkeypatch.setattr(neuralsplice, "secure_urlopen", response)
    model = neuralsplice.NeuralSpliceAdapter().list_models(URL).models[0]
    assert model.context_window is None
    assert not model.capabilities and not model.supports_tools
