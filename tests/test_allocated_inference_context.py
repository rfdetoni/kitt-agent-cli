"""Only a trusted, exact loaded model can increase an Agent context budget."""
from __future__ import annotations

import io
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from kitt.adapters.providers.backends.openai_chat import extract_openai_model_capabilities
from kitt.adapters.providers.client import LLMClient
from kitt.adapters.providers.endpoint_security import ProviderEndpointTrustStore
from kitt.domain.entities import ModelProfile
from kitt.domain.local_model import effective_context_window
from kitt.domain.providers import ProviderProtocolError

ENDPOINT = "http://192.168.1.8:8080/v1"
SERVER = "e407aa9e-fef9-4f90-a71a-338839906c47"
BOOT = "e407aa9e-fef9-4f90-a71a-338839906c48"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "state"))
    profile = ModelProfile("remoto", "MiniCPM5", base_url=ENDPOINT, protocol="openai-compatible",
                           context_window=4096, discovered_context_window=4096)
    trust = ProviderEndpointTrustStore()
    trust.trust("remoto", ENDPOINT)
    trust.trust("kitt-inference", ENDPOINT)
    calls = []
    response = {
        "provider": "kitt-inference", "api_version": 1, "server_id": SERVER, "boot_id": BOOT,
        "loaded_model": "MiniCPM5", "state": "ready", "context_window": 16384,
        "session_protocols": ["full_chat"], "capabilities": ["full_chat"],
        "default_generation_settings": {"n_ctx": 65536}, "n_ctx_train": 131072,
    }
    status = {"server_id": SERVER, "boot_id": BOOT, "state": "ready"}

    class Response(io.BytesIO):
        status = 200

    def wire(req, **kwargs):
        calls.append(req.full_url)
        assert req.get_method() == "GET" and req.data is None
        assert kwargs["local_only"] is True and kwargs["timeout"] == 0.75
        return Response(json.dumps(status if req.full_url.endswith("/v1/status") else response).encode())

    monkeypatch.setattr("kitt.adapters.providers.backends.kitt_inference.secure_urlopen", wire)
    monkeypatch.setattr("kitt.adapters.providers.client.resolve_endpoint_credential", lambda *_a, **_kw: None)
    return SimpleNamespace(profile=profile, calls=calls, response=response, status=status)


@pytest.mark.parametrize("native", [True, False])
def test_old_generated_4096_uses_exact_ready_server_capacity(setup, native):
    profile = setup.profile
    if native:
        profile = replace(profile, backend="kitt-inference", protocol="kitt-inference")
    selected = LLMClient.discover_inference_context(profile)
    assert selected.context_window == selected.discovered_context_window == 16384
    assert selected.auto_context is True
    assert setup.calls == ["http://192.168.1.8:8080/props"]
    assert (selected.backend, selected.protocol, selected.model, selected.base_url) == (
        profile.backend, profile.protocol, profile.model, profile.base_url)
    assert profile.context_window == 4096


def test_explicit_cap_and_legacy_distinct_numeric_cap_respected(setup):
    fixed = replace(setup.profile, auto_context=False)
    selected = LLMClient.discover_inference_context(fixed)
    assert selected.context_window == effective_context_window(selected) == 4096
    assert selected.discovered_context_window == 16384 and selected.auto_context is False
    legacy = replace(setup.profile, context_window=8192)
    assert effective_context_window(LLMClient.discover_inference_context(legacy)) == 8192
    setup.response["context_window"] = 2048
    assert effective_context_window(LLMClient.discover_inference_context(fixed)) == 2048


@pytest.mark.parametrize("field,value", [("loaded_model", "different"), ("state", "loading"),
                                       ("state", "idle_unloaded"), ("context_window", None),
                                       ("context_window", 2**32), ("api_version", 3)])
def test_mismatch_unready_invalid_context_never_accepted(setup, field, value):
    setup.response[field] = value
    with pytest.raises(ProviderProtocolError):
        LLMClient.discover_inference_context(setup.profile)
    assert len(setup.calls) == 1


def test_older_props_require_status_in_same_server_epoch(setup):
    del setup.response["state"]
    assert effective_context_window(LLMClient.discover_inference_context(setup.profile)) == 16384
    assert setup.calls == ["http://192.168.1.8:8080/props", "http://192.168.1.8:8080/v1/status"]
    setup.status["boot_id"] = SERVER
    with pytest.raises(ProviderProtocolError, match="identity"):
        LLMClient.discover_inference_context(setup.profile)


def test_unrelated_generic_endpoint_has_no_context_promotion(setup):
    setup.response["provider"] = "unrelated"
    assert LLMClient.discover_inference_context(setup.profile) is setup.profile


@pytest.mark.parametrize("endpoint", ["http://192.168.1.9:8080/v1", "https://203.0.113.1/v1",
                                      "http://169.254.169.254/v1", "https://private.lan/v1",
                                      "http://192.168.1.8:8080/custom/v1"])
def test_untrusted_or_nonprivate_endpoint_never_dialed(setup, endpoint):
    if "192.168.1.9" not in endpoint:
        ProviderEndpointTrustStore().trust("remoto", endpoint)
    model = replace(setup.profile, base_url=endpoint)
    assert LLMClient.discover_inference_context(model) is model
    assert setup.calls == []


def test_model_listing_does_not_treat_aggregate_or_training_limit_as_capacity():
    entry = {"owned_by": "kitt-inference", "loaded": True, "context_window": 8192,
             "meta": {"n_ctx": 65536, "n_ctx_train": 131072}}
    assert extract_openai_model_capabilities(entry)[0] == 8192
    entry["loaded"] = False
    assert extract_openai_model_capabilities(entry)[0] is None


def test_context_policy_roundtrips(tmp_path, setup):
    from kitt.router.router import TaskRouter
    router = TaskRouter(str(tmp_path))
    router.config.profiles["execute"] = replace(setup.profile, auto_context=False)
    router.save_config(str(tmp_path))
    saved = TaskRouter(str(tmp_path)).config.profiles["execute"]
    assert saved.auto_context is False and saved.context_window == 4096


def test_actual_turn_budget_uses_negotiated_window_before_model_call(tmp_path, setup, monkeypatch):
    from kitt.composition.turn import build_turn_processor
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_events import BudgetApplied
    from tests.test_shell_wire import Client

    processor = build_turn_processor(root_dir=str(tmp_path),
        config=RuntimeConfig(history_enabled=False, persistence_enabled=False, semantic_mode="local"))
    try:
        monkeypatch.setattr(processor, "_resolve_execution_profile",
                            lambda *_: ("execute", setup.profile, None, None))
        created = []
        def factory(profile, **_kwargs):
            created.append(profile)
            client = Client(["Done."], wire_format="json")
            client.profile = profile
            return client
        monkeypatch.setattr(processor, "model_client_factory", factory)
        events = list(processor.run_turn(TurnCommand("fixture", "Say hello.", no_history=True)))
        assert any(isinstance(event, BudgetApplied) and event.window_size == 16384 for event in events)
        assert any(p.model == "MiniCPM5" and effective_context_window(p) == 16384 for p in created)
    finally:
        processor.close()
        processor.registry.close()
