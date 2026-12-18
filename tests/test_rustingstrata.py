"""First-class RustingStrata support (fake transport, no server).

The server is OpenAI-compatible with llama-server-shaped /props and
/tokenize, but it has no cache_prompt/id_slot fields, its json_schema
support is a documented subset, tool_choice="required" does not force
a call, and naming another known model switches the loaded model.
These tests pin the client behaviour around those facts.
"""
from __future__ import annotations

import io
import json
import urllib.error

import pytest

from kitt.adapters.providers import client as client_module
from kitt.adapters.providers.backends import local_server, openai_chat
from kitt.adapters.providers.backends import rustingstrata as strata_module
from kitt.adapters.providers.backends.rustingstrata import RustingStrataAdapter
from kitt.adapters.providers.catalog import BUILTIN_PROVIDERS
from kitt.adapters.providers.constrained import (
    action_envelope_schema,
    json_schema_subset,
    select_action_route,
)
from kitt.adapters.providers.privacy import profile_processing_is_local
from kitt.adapters.providers.registry import ProviderRegistry
from kitt.domain.entities import ModelProfile
from kitt.domain.local_model import is_local_profile, native_tools_supported
from kitt.domain.providers import LLMRequest

BASE = "http://127.0.0.1:8080/v1"


class FakeResponse:
    def __init__(self, payload=None, *, lines=None, status=200):
        self.status = status
        self._body = json.dumps(payload or {}).encode("utf-8")
        self._lines = lines or []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=-1):
        return self._body if size < 0 else self._body[:size]

    def __iter__(self):
        return iter(self._lines)


def sse(*chunks, usage=None):
    lines = []
    for chunk in chunks:
        lines.append(
            ("data: " + json.dumps(
                {"choices": [{"delta": {"content": chunk}}]}) + "\n"
            ).encode("utf-8"))
    if usage is not None:
        lines.append(
            ("data: " + json.dumps({"choices": [], "usage": usage}) + "\n"
             ).encode("utf-8"))
    lines.append(b"data: [DONE]\n")
    return lines


def profile(**overrides):
    values = dict(
        backend="rustingstrata",
        protocol="rustingstrata",
        model="qwen4",
        base_url=BASE,
        context_window=65536,
        supports_tools=False,
        supports_json=True,
        supports_grammar=True,
        supports_thinking=True,
        wire_format="json",
    )
    values.update(overrides)
    return ModelProfile(**values)


def request(**overrides):
    values = dict(
        model="qwen4",
        base_url=BASE,
        messages=[{"role": "user", "content": "read alpha"}],
        system_prompt="system",
        temperature=0.0,
        think=False,
    )
    values.update(overrides)
    return LLMRequest(**values)


ENVELOPE = json.dumps({"actions": [
    {"operation": "repo.read", "arguments": {"path": "alpha"}}]})

PROPS = {
    "default_generation_settings": {"n_ctx": 65536, "n_ctx_train": 262144},
    "model_alias": "qwen4",
    "total_slots": 2,
    "chat_template": "{% if enable_thinking %}...{% endif %}",
}
MODELS = {"data": [
    {"id": "qwen4", "owned_by": "strata",
     "meta": {"n_ctx": 65536, "n_ctx_train": 262144,
              "reasoning_effort": "medium"}},
    {"id": "gemma4-31b", "owned_by": "strata",
     "meta": {"n_ctx": 131072}},
]}


@pytest.fixture(autouse=True)
def _clean_caches():
    local_server.clear_probe_cache()
    client_module.clear_think_cache()
    client_module.clear_warm_registry()
    openai_chat._DISCOVERED_MODELS_CACHE.clear()
    yield
    local_server.clear_probe_cache()
    client_module.clear_think_cache()
    client_module.clear_warm_registry()
    openai_chat._DISCOVERED_MODELS_CACHE.clear()


# --- catalog / registry / privacy --------------------------------------

def test_catalog_entry_is_local_with_strata_defaults():
    descriptor = next(p for p in BUILTIN_PROVIDERS if p.id == "rustingstrata")
    assert descriptor.protocol == "rustingstrata"
    assert descriptor.base_url == BASE
    assert descriptor.local is True
    assert descriptor.supports_model_discovery is True


def test_registry_resolves_strata_adapter():
    registry = ProviderRegistry()
    adapter = registry.get_adapter_for_provider("rustingstrata")
    assert isinstance(adapter, RustingStrataAdapter)
    assert isinstance(
        registry.get_adapter_for_provider("strata"), RustingStrataAdapter)


def test_strata_profile_is_local_without_endpoint():
    bare = profile(base_url="")
    assert is_local_profile(bare)
    assert profile_processing_is_local(bare)


def test_native_tools_require_discovered_support():
    assert not native_tools_supported(profile(supports_tools=False))
    assert native_tools_supported(profile(supports_tools=True))


# --- discovery -----------------------------------------------------------

def _install_discovery(monkeypatch, *, models=MODELS, props=PROPS):
    def fake_local(req, timeout=0, **kwargs):
        assert req.full_url.endswith("/props")
        return FakeResponse(props)

    def fake_openai(req, timeout=0, **kwargs):
        assert req.full_url.endswith("/models")
        return FakeResponse(models)

    monkeypatch.setattr(local_server, "secure_urlopen", fake_local)
    monkeypatch.setattr(openai_chat, "secure_urlopen", fake_openai)


def test_discovery_enriches_only_the_loaded_model(monkeypatch):
    _install_discovery(monkeypatch)
    models = RustingStrataAdapter().list_models(BASE, "").models
    assert [m.id for m in models] == ["qwen4", "gemma4-31b"]
    loaded, other = models
    assert loaded.provider_id == "rustingstrata"
    assert loaded.context_window == 65536
    assert loaded.supports_json and loaded.supports_grammar
    assert loaded.supports_thinking
    assert loaded.raw_metadata["loaded"] is True
    assert loaded.raw_metadata["total_slots"] == 2
    # The unloaded model keeps its own advertised window, not /props.
    assert other.context_window == 131072
    assert other.raw_metadata["loaded"] is False


def test_discovery_falls_back_to_props_when_models_fails(monkeypatch):
    def fake_local(req, timeout=0, **kwargs):
        return FakeResponse(PROPS)

    def fake_openai(req, timeout=0, **kwargs):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(local_server, "secure_urlopen", fake_local)
    monkeypatch.setattr(openai_chat, "secure_urlopen", fake_openai)
    models = RustingStrataAdapter().list_models(BASE, "").models
    assert len(models) == 1
    assert models[0].id == "qwen4"
    assert models[0].context_window == 65536
    assert models[0].supports_json and models[0].supports_grammar


def test_health_uses_health_endpoint(monkeypatch):
    monkeypatch.setattr(
        strata_module, "secure_urlopen",
        lambda req, timeout=0, **kw: FakeResponse({"status": "ok"}))
    health = RustingStrataAdapter().health(BASE, "")
    assert health.status == "healthy"


def test_health_unloaded_is_healthy_with_no_models(monkeypatch):
    monkeypatch.setattr(
        strata_module, "secure_urlopen",
        lambda req, timeout=0, **kw: FakeResponse(
            {"status": "ok", "unloaded": True}))
    health = RustingStrataAdapter().health(BASE, "")
    assert health.status == "healthy" and health.models_available == 0


def test_health_auth_error_is_unhealthy(monkeypatch):
    def fake(req, timeout=0, **kw):
        raise urllib.error.HTTPError(
            req.full_url, 401, "unauthorized", {}, io.BytesIO(b""))

    monkeypatch.setattr(strata_module, "secure_urlopen", fake)
    health = RustingStrataAdapter().health(BASE, "wrong")
    assert health.status == "unhealthy"


# --- action routes --------------------------------------------------------

def test_route_prefers_schema_over_grammar_for_strata():
    route = select_action_route(profile(), [{"name": "kitt_runtime"}])
    assert route.kind == "schema"
    assert route.schema is not None


def test_route_native_only_with_discovered_tools():
    route = select_action_route(
        profile(supports_tools=True), [{"name": "kitt_runtime"}])
    assert route.kind == "native"


def test_route_grammar_then_text_fallbacks():
    assert select_action_route(
        profile(supports_json=False), [{"name": "kitt_runtime"}]).kind == "grammar"
    assert select_action_route(
        profile(supports_json=False, supports_grammar=False),
        [{"name": "kitt_runtime"}]).kind == "text"


def test_json_schema_subset_strips_unsupported_keys():
    subset = json_schema_subset(action_envelope_schema(max_actions=4))
    text = json.dumps(subset)
    for banned in ("minItems", "maxItems", "additionalProperties",
                   "pattern", "minLength"):
        assert banned not in text
    assert '"actions"' in text and '"array"' in text
    # The canonical schema is untouched.
    assert "minItems" in json.dumps(action_envelope_schema(max_actions=4))


# --- wire behaviour ---------------------------------------------------------

def _capture_chat(monkeypatch, responses):
    payloads = []
    queue = list(responses)

    def fake(req, timeout=0, **kwargs):
        payloads.append(json.loads(req.data.decode("utf-8")))
        outcome = queue.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(openai_chat, "secure_urlopen", fake)
    return payloads


def test_wire_schema_route_think_off_and_sampling(monkeypatch):
    payloads = _capture_chat(monkeypatch, [FakeResponse(lines=sse(ENVELOPE))])
    route = select_action_route(profile(), [{"name": "kitt_runtime"}])
    chunks = list(RustingStrataAdapter().stream(request(
        structured_action=True,
        response_schema=route.schema,
        sampling={"top_p": 0.9, "top_k": 20, "min_p": 0.05,
                  "repeat_penalty": 1.05, "seed": 7, "stop": ["END"],
                  "presence_penalty": 0.5},
    )))
    assert "repo.read" in "".join(chunks)
    payload = payloads[0]
    assert "grammar" not in payload
    assert "cache_prompt" not in payload and "id_slot" not in payload
    schema = payload["response_format"]["json_schema"]["schema"]
    assert "minItems" not in json.dumps(schema)
    assert payload["reasoning_effort"] == "none"
    assert payload["chat_template_kwargs"]["enable_thinking"] is False
    for key in ("top_p", "top_k", "min_p", "repeat_penalty", "seed", "stop"):
        assert key in payload
    # Not in the family sampling policy: never forwarded.
    assert "presence_penalty" not in payload


def test_wire_grammar_route_never_sends_response_format(monkeypatch):
    payloads = _capture_chat(monkeypatch, [FakeResponse(lines=sse(ENVELOPE))])
    list(RustingStrataAdapter().stream(request(structured_action=True)))
    payload = payloads[0]
    assert payload["grammar"].startswith("root ::=")
    assert "response_format" not in payload


def test_grammar_400_falls_back_to_schema(monkeypatch):
    error = urllib.error.HTTPError(
        BASE, 400, "bad grammar", {}, io.BytesIO(b"grammar parse error"))
    payloads = _capture_chat(
        monkeypatch, [error, FakeResponse(lines=sse(ENVELOPE))])
    chunks = list(RustingStrataAdapter().stream(
        request(structured_action=True)))
    assert "repo.read" in "".join(chunks)
    assert "grammar" in payloads[0]
    assert "grammar" not in payloads[1]
    schema = payloads[1]["response_format"]["json_schema"]["schema"]
    assert "minItems" not in json.dumps(schema)


def test_usage_cached_tokens_and_timings_preserved(monkeypatch):
    usage = {
        "prompt_tokens": 1000, "completion_tokens": 10,
        "prompt_tokens_details": {"cached_tokens": 900},
    }
    lines = sse("ok", usage=usage)
    lines.insert(-1, ("data: " + json.dumps({
        "choices": [], "usage": usage,
        "timings": {"cache_n": 900, "prompt_n": 100, "prompt_ms": 50.0,
                    "predicted_n": 10, "predicted_ms": 20.0}}) + "\n"
    ).encode("utf-8"))
    _capture_chat(monkeypatch, [FakeResponse(lines=lines)])
    seen = []
    list(RustingStrataAdapter().stream(
        request(usage_callback=seen.append)))
    assert seen and seen[-1]["prompt_tokens_details"]["cached_tokens"] == 900
    assert seen[-1]["timings"]["prompt_n"] == 100


# --- client integration ------------------------------------------------------

def _client(**overrides):
    return client_module.LLMClient(profile=profile(**overrides))


def test_client_preserve_thinking_round_trip(monkeypatch):
    payloads = _capture_chat(monkeypatch, [
        FakeResponse(lines=sse("<think>secret plan</think>answer one")),
        FakeResponse(lines=sse("answer two")),
    ])
    client = _client()
    first = "".join(client.chat_stream(
        [{"role": "user", "content": "hi"}],
        session_key="sess-1", think=False))
    assert "answer one" in first
    # History stores the stripped answer; the wire gets the think back.
    list(client.chat_stream(
        [{"role": "user", "content": "hi"},
         {"role": "assistant", "content": "answer one"},
         {"role": "user", "content": "again"}],
        session_key="sess-1", think=False))
    second = payloads[1]
    assistant = [m for m in second["messages"]
                 if m["role"] == "assistant"][0]
    assert assistant["content"] == "<think>secret plan</think>answer one"
    assert second["chat_template_kwargs"]["preserve_thinking"] is True
    assert "cache_prompt" not in second and "id_slot" not in second


def test_client_think_cache_is_session_scoped(monkeypatch):
    payloads = _capture_chat(monkeypatch, [
        FakeResponse(lines=sse("<think>secret plan</think>answer one")),
        FakeResponse(lines=sse("answer two")),
    ])
    client = _client()
    list(client.chat_stream(
        [{"role": "user", "content": "hi"}],
        session_key="sess-1", think=False))
    list(client.chat_stream(
        [{"role": "assistant", "content": "answer one"},
         {"role": "user", "content": "again"}],
        session_key="sess-2", think=False))
    assistant = [m for m in payloads[1]["messages"]
                 if m["role"] == "assistant"][0]
    assert "secret plan" not in assistant["content"]


def test_client_no_slot_hold_for_strata():
    client = _client()
    assert client.hold_conversation_cache("sess-1") is False
    assert client.release_conversation_cache("sess-1") is False


def test_client_exact_token_counter_uses_tokenize(monkeypatch):
    def fake(req, timeout=0, **kwargs):
        if req.full_url.endswith("/props"):
            return FakeResponse(PROPS)
        assert req.full_url.endswith("/tokenize")
        return FakeResponse({"tokens": [1, 2, 3, 4]})

    monkeypatch.setattr(local_server, "secure_urlopen", fake)
    counter = client_module.LLMClient.exact_token_counter(profile())
    assert counter is not None
    assert counter("hello world") == 4


def test_warm_skips_when_profile_model_is_other_known_model(monkeypatch):
    calls = []

    def fake(req, timeout=0, **kwargs):
        calls.append(req.full_url)
        return FakeResponse(MODELS)

    monkeypatch.setattr(client_module, "secure_urlopen", fake)
    client = _client(model="gemma4-31b")
    client._send_warm(backend="rustingstrata", base_url=BASE, session_key="s", prefix_text="frozen", keep_alive=None, timeout=1.0, transport=None)
    # Only discovery ran; no chat ping that would switch the model.
    assert calls == [f"{BASE}/models".replace("/v1/v1", "/v1")] or all(
        url.endswith("/v1/models") for url in calls)


def test_warm_pings_loaded_model_with_think_off(monkeypatch):
    payloads = []

    def fake(req, timeout=0, **kwargs):
        if req.full_url.endswith("/v1/models"):
            return FakeResponse(MODELS)
        payloads.append(json.loads(req.data.decode("utf-8")))
        return FakeResponse({"choices": []})

    monkeypatch.setattr(client_module, "secure_urlopen", fake)
    _client()._send_warm(backend="rustingstrata", base_url=BASE, session_key="s", prefix_text="frozen", keep_alive=None, timeout=1.0, transport=None)
    assert len(payloads) == 1
    assert payloads[0]["model"] == "qwen4"
    assert payloads[0]["reasoning_effort"] == "none"
    assert "id_slot" not in payloads[0]


def test_rustingstrata_prepare_payload_reasoning_effort():
    adapter = RustingStrataAdapter()
    cases = [
        (0, None, "none", False),
        (25, None, "low", None),
        (50, None, "medium", None),
        (75, None, "high", None),
        (100, None, "max", None),
        (0, True, "low", True),
        (100, False, "none", False),
        (None, None, None, None),
    ]
    for effort, think, expected_level, expected_enable in cases:
        payload = {}
        adapter._prepare_payload(
            request(think=think, reasoning_effort=effort),
            payload,
        )
        if expected_level is None:
            assert "reasoning_effort" not in payload
        else:
            assert payload["reasoning_effort"] == expected_level
        if expected_enable is None:
            assert "enable_thinking" not in payload.get("chat_template_kwargs", {})
        else:
            assert payload["chat_template_kwargs"]["enable_thinking"] is expected_enable


def test_openai_chat_prepare_payload_reasoning_effort(monkeypatch):
    adapter = openai_chat.OpenAIChatAdapter()

    monkeypatch.setattr(local_server, "probe_llamacpp", lambda *args, **kwargs: object())
    payload = {}
    adapter._prepare_payload(
        request(base_url=BASE, think=None, reasoning_effort=75),
        payload,
    )
    assert payload["reasoning_effort"] == "high"

    # Without llama.cpp probe confirmation, reasoning_effort is omitted.
    monkeypatch.setattr(local_server, "probe_llamacpp", lambda *args, **kwargs: None)
    payload_no_probe = {}
    adapter._prepare_payload(
        request(base_url=BASE, think=None, reasoning_effort=75),
        payload_no_probe,
    )
    assert payload_no_probe == {}

    # Remote endpoints are never touched even if probe_llamacpp would return truthy.
    monkeypatch.setattr(local_server, "probe_llamacpp", lambda *args, **kwargs: object())
    payload_remote = {}
    adapter._prepare_payload(
        request(base_url="https://api.example.com/v1", think=None, reasoning_effort=75),
        payload_remote,
    )
    assert payload_remote == {}
