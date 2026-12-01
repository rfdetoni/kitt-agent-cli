from unittest.mock import patch

import pytest

from kitt.llm.domain import ProviderAuthError, ProviderCapabilityError
from kitt.llm.providers.base import LLMRequest
from kitt.llm.providers.google_vertex_adc import GoogleVertexADCAdapter
from kitt.llm.privacy import profile_processing_is_local
from kitt.domain.entities import ModelProfile


def test_vertex_adc_uses_fixed_endpoint_and_own_token(monkeypatch):
    monkeypatch.setenv("KITT_VERTEX_PROJECT", "example-project")
    monkeypatch.setenv("KITT_VERTEX_LOCATION", "global")
    with patch("kitt.llm.providers.google_vertex_adc._access_token", return_value="adc-test"), patch(
            "kitt.llm.providers.google_vertex_adc.OpenAIChatAdapter.stream", return_value=iter(["answer"])) as stream:
        req = LLMRequest(model="google/example-model", messages=[{"role": "user", "content": "hello"}],
                         extra_headers={"Authorization": "unexpected"})
        assert list(GoogleVertexADCAdapter().stream(req)) == ["answer"]
        forwarded = stream.call_args.args[0]
        assert forwarded.base_url == "https://aiplatform.googleapis.com/v1/projects/example-project/locations/global/endpoints/openapi/chat/completions"
        assert forwarded.api_key == "adc-test"
        assert forwarded.extra_headers == {}
        assert req.api_key is None


def test_vertex_rejects_egress_and_tools_before_auth(monkeypatch):
    monkeypatch.setenv("KITT_VERTEX_PROJECT", "example-project")
    monkeypatch.setenv("KITT_VERTEX_LOCATION", "global")
    adapter = GoogleVertexADCAdapter()
    with patch("kitt.llm.providers.google_vertex_adc._access_token") as token:
        with pytest.raises(ProviderAuthError):
            list(adapter.stream(LLMRequest(model="google/m", messages=[], base_url="https://example.com")))
        with pytest.raises(ProviderCapabilityError):
            list(adapter.stream(LLMRequest(model="google/m", messages=[], tool_definitions=[{"name": "shell"}])))
        token.assert_not_called()


def test_external_protocol_never_classified_local():
    assert not profile_processing_is_local(ModelProfile(
        backend="local", model="google/m", protocol="google-vertex-adc"))
