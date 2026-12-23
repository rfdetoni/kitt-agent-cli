"""F2 llama.cpp server: /props discovery, slot pinning, /tokenize,
generic-backend promotion and LM Studio native contexts.

All transports are fakes; no llama.cpp/GPU/network required.
"""
from __future__ import annotations

import io
import json
from unittest.mock import MagicMock, patch

import pytest

from kitt.adapters.providers.backends import local_server
from kitt.adapters.providers.backends.llamacpp import LlamaCppAdapter
from kitt.adapters.providers.backends.local_server import (
    acquire_slot,
    clear_probe_cache,
    descriptor_from_props,
    hold_slot,
    parse_llamacpp_props,
    parse_lmstudio_models,
    probe_llamacpp,
    release_slot,
    slot_assignments,
    tokenize_count,
)
from kitt.adapters.providers.backends.openai_chat import OpenAIChatAdapter
from kitt.adapters.providers.backends.openai_compatible import (
    OpenAICompatibleAdapter,
)
from kitt.adapters.providers.catalog import ProviderCatalogService
from kitt.adapters.providers.client import LLMClient
from kitt.adapters.providers.constrained import select_action_route
from kitt.application.token_ledger import TokenLedger
from kitt.domain.entities import ModelProfile
from kitt.domain.providers import (
    LLMRequest,
    ProviderDiscoveryStatus,
)

PROPS = {
    "default_generation_settings": {"n_ctx": 8192, "params": {}},
    "total_slots": 2,
    "model_path": "/models/qwen2.5-7b-q4.gguf",
    "chat_template": "{{ messages }}",
    "modalities": {"vision": False},
}
DEFS = [{"name": "kitt_runtime", "description": "runtime",
         "args": {"operation": "string", "arguments": "object"}}]


@pytest.fixture(autouse=True)
def _clean_local_state():
    clear_probe_cache()
    yield
    clear_probe_cache()


class _FakeResponse(io.BytesIO):
    headers: dict = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _transport(monkeypatch, routes):
    """routes: url-suffix -> dict payload | Exception. Records requests."""
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        for suffix, payload in routes.items():
            if req.full_url.endswith(suffix):
                if isinstance(payload, Exception):
                    raise payload
                if isinstance(payload, bytes):
                    return _FakeResponse(payload)
                return _FakeResponse(json.dumps(payload).encode())
        raise OSError(f"unexpected url {req.full_url}")

    monkeypatch.setattr(local_server, "secure_urlopen", fake_urlopen)
    return calls


def _sse(content):
    chunk = {"choices": [{"delta": {"content": content},
                          "finish_reason": "stop"}]}
    return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()


# --- /props parsing & discovery ----------------------------------------------

def test_parse_props_real_shape():
    props = parse_llamacpp_props(PROPS)
    assert props.context_window == 8192
    assert props.total_slots == 2
    assert props.model_id == "qwen2.5-7b-q4.gguf"
    assert props.has_chat_template
    descriptor = descriptor_from_props(props)
    assert descriptor.context_window == 8192
    assert descriptor.supports_grammar and descriptor.supports_json
    assert not descriptor.supports_tools  # template does not certify tools


@pytest.mark.parametrize("data", [
    None, [], {}, {"total_slots": 2},
    {"default_generation_settings": {"n_ctx": 8192}},  # no second marker
    {"default_generation_settings": "nope", "total_slots": 2},
    {"default_generation_settings": {"n_ctx": "8192"}, "total_slots": "2",
     "model_path": "/m.gguf"},
])
def test_parse_props_defensive(data):
    props = parse_llamacpp_props(data)
    if isinstance(data, dict) and data.get("model_path"):
        # Shape is llama.cpp's but numbers are garbled: no invented values.
        assert props is not None
        assert props.context_window is None and props.total_slots is None
    else:
        assert props is None


def test_probe_cached_and_fail_safe(monkeypatch):
    calls = _transport(monkeypatch, {"/props": PROPS})
    assert probe_llamacpp("http://localhost:8080/v1").total_slots == 2
    assert probe_llamacpp("http://localhost:8080").total_slots == 2
    assert len(calls) == 1  # positive cache, root-normalized key
    assert calls[0].full_url == "http://localhost:8080/props"

    clear_probe_cache()
    _transport(monkeypatch, {"/props": OSError("refused")})
    assert probe_llamacpp("http://localhost:8080") is None


def test_llamacpp_list_models_merges_props(monkeypatch):
    _transport(monkeypatch, {"/props": PROPS})
    models = {"data": [{"id": "qwen", "meta": {"n_ctx": 32768}}]}
    with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen",
               return_value=_FakeResponse(json.dumps(models).encode())):
        result = LlamaCppAdapter().list_models("http://localhost:8080")
    assert result.status == ProviderDiscoveryStatus.SUCCESS
    (model,) = result.models
    assert model.provider_id == "llamacpp"
    assert model.context_window == 8192  # per-slot n_ctx wins over meta
    assert model.supports_grammar and model.supports_json
    assert model.raw_metadata["total_slots"] == 2


def test_llamacpp_list_models_props_only_and_no_props(monkeypatch):
    _transport(monkeypatch, {"/props": PROPS})
    with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen",
               side_effect=OSError("no models endpoint")):
        result = LlamaCppAdapter().list_models("http://localhost:8080")
    assert [m.id for m in result.models] == ["qwen2.5-7b-q4.gguf"]

    clear_probe_cache()
    _transport(monkeypatch, {"/props": OSError("old build")})
    models = {"data": [{"id": "qwen"}]}
    with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen",
               return_value=_FakeResponse(json.dumps(models).encode())):
        result = LlamaCppAdapter().list_models("http://localhost:8080")
    assert result.models[0].provider_id == "llamacpp"
    assert not result.models[0].supports_grammar  # no promotion w/o proof


def test_generic_local_discovery_promoted_by_props(monkeypatch):
    _transport(monkeypatch, {"/props": PROPS})
    models = {"data": [{"id": "qwen"}]}
    adapter = OpenAICompatibleAdapter(provider_id="local")
    with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen",
               return_value=_FakeResponse(json.dumps(models).encode())):
        result = adapter.list_models("http://localhost:8080/v1")
    assert result.models[0].supports_grammar
    assert result.models[0].context_window == 8192


def test_lmstudio_native_contexts(monkeypatch):
    assert parse_lmstudio_models({"data": [
        {"id": "a", "loaded_context_length": 4096,
         "max_context_length": 32768},
        {"id": "b", "max_context_length": 16384},
        {"id": "c"}, {"nope": True},
    ]}) == {"a": 4096, "b": 16384}
    assert parse_lmstudio_models({"unexpected": []}) == {}

    _transport(monkeypatch, {
        "/props": OSError("not llama.cpp"),
        "/api/v0/models": {"data": [
            {"id": "a", "loaded_context_length": 4096,
             "max_context_length": 32768}]},
    })
    models = {"data": [{"id": "a", "context_length": 32768}]}
    adapter = OpenAICompatibleAdapter(provider_id="lmstudio")
    with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen",
               return_value=_FakeResponse(json.dumps(models).encode())):
        result = adapter.list_models("http://localhost:1234")
    assert result.models[0].context_window == 4096  # loaded wins


def test_catalog_registers_llamacpp(tmp_path):
    catalog = ProviderCatalogService(cache_dir=str(tmp_path))
    provider = catalog.provider("llamacpp")
    assert provider is not None and provider.local
    assert provider.protocol == "llamacpp"
    assert provider.base_url == "http://localhost:8080"


@pytest.mark.asyncio
async def test_tui_model_selection_applies_llamacpp_discovery(tmp_path, monkeypatch):
    from kitt.composition.runtime import KittRuntime
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.interface.tui.app import KittUIApp
    from kitt.router.router import TaskRouter

    _transport(monkeypatch, {"/props": PROPS})
    models = {"data": [{"id": "qwen", "meta": {"n_ctx": 32768}}]}
    monkeypatch.setattr("kitt.adapters.providers.backends.openai_chat.secure_urlopen",
                        lambda *_a, **_kw: _FakeResponse(json.dumps(models).encode()))
    runtime = KittRuntime.build(tmp_path, RuntimeConfig(history_enabled=False, persistence_enabled=False))
    try:
        ui = KittUIApp(runtime, no_animation=True)
        try:
            await ui._set_model_role("principal", "qwen", "llamacpp", "http://localhost:18085")
            router = TaskRouter(str(tmp_path))
            router.load_config(str(tmp_path))
            profile = router.config.profiles["execute"]
            assert profile.backend == "llamacpp" and profile.protocol == "llamacpp"
            assert profile.context_window == 8192
            assert profile.discovered_context_window == 8192
            assert profile.supports_grammar and profile.supports_json
        finally:
            await ui.shutdown()
    finally:
        await runtime.aclose()


# --- route preference ----------------------------------------------------------

def test_grammar_preferred_over_schema_for_llamacpp():
    profile = ModelProfile(
        backend="llamacpp", model="qwen", base_url="http://localhost:8080/v1",
        supports_tools=False, supports_json=True, supports_grammar=True,
        wire_format="json")
    assert select_action_route(profile, DEFS).kind == "grammar"
    generic = ModelProfile(
        backend="my-local", model="qwen", base_url="http://localhost:8080/v1",
        supports_tools=False, supports_json=False, supports_grammar=True,
        wire_format="json")
    assert select_action_route(generic, DEFS).kind == "grammar"


# --- slot pinning --------------------------------------------------------------

def test_two_conversations_keep_distinct_slots():
    first = acquire_slot("http://localhost:8080", "conv-a", 2)
    second = acquire_slot("http://localhost:8080", "conv-b", 2)
    assert first.slot != second.slot
    first.release()
    second.release()
    # Alternating rounds reacquire the same assignment (approval/tool gap).
    assert acquire_slot("http://localhost:8080", "conv-a", 2).slot == first.slot
    assert acquire_slot("http://localhost:8080", "conv-b", 2).slot == second.slot


def test_hash_collision_probes_to_free_slot():
    # Find two keys colliding mod 2; pinning must still separate them.
    from kitt.adapters.providers.backends.local_server import _preferred_slot

    keys = [f"conv-{i}" for i in range(20)]
    by_slot = {}
    pair = None
    for key in keys:
        slot = _preferred_slot(key, 2)
        if slot in by_slot:
            pair = (by_slot[slot], key)
            break
        by_slot[slot] = key
    assert pair is not None
    a = acquire_slot("http://localhost:8080", pair[0], 2)
    b = acquire_slot("http://localhost:8080", pair[1], 2)
    assert a.slot != b.slot


def test_single_slot_degrades_without_error():
    a = acquire_slot("http://localhost:8080", "conv-a", 1)
    b = acquire_slot("http://localhost:8080", "conv-b", 1)
    assert a.slot == b.slot == 0
    assert acquire_slot("http://localhost:8080", "conv-a", None) is None
    assert acquire_slot("http://localhost:8080", "", 2) is None


def test_hold_prevents_takeover_until_released():
    held = hold_slot("http://localhost:8080", "conv-a", 2)
    other = acquire_slot("http://localhost:8080", "conv-b", 2)
    assert other.slot != held
    other.release()
    release_slot("http://localhost:8080", "conv-a")
    assert slot_assignments("http://localhost:8080")["conv-a"] == held


# --- stream payload ------------------------------------------------------------

def _stream(monkeypatch, request, props=PROPS):
    _transport(monkeypatch, {"/props": props})
    captured = {}

    def fake_chat(req, timeout=None):
        captured["payload"] = json.loads(req.data.decode())
        return _FakeResponse(_sse(
            '{"operation":"final_response","arguments":{"content":"done"}}'))

    monkeypatch.setattr(
        "kitt.adapters.providers.backends.openai_chat.secure_urlopen",
        fake_chat)
    out = "".join(OpenAIChatAdapter().stream(request))
    return out, captured["payload"]


def test_stream_sends_cache_prompt_and_pinned_slot(monkeypatch):
    request = LLMRequest(
        model="qwen", base_url="http://localhost:8080/v1",
        messages=[{"role": "user", "content": "hi"}],
        tool_definitions=DEFS, structured_action=True,
        conversation_key="conv-a")
    out, payload = _stream(monkeypatch, request)
    assert out == "done"
    assert payload["cache_prompt"] is True
    assert payload["id_slot"] in (0, 1)
    assert "grammar" in payload and "tools" not in payload
    # Same conversation, next round: same slot.
    _out, again = _stream(monkeypatch, request)
    assert again["id_slot"] == payload["id_slot"]


def test_stream_without_conversation_key_sends_no_slot_fields(monkeypatch):
    calls = _transport(monkeypatch, {"/props": PROPS})
    request = LLMRequest(
        model="qwen", base_url="http://localhost:8080/v1",
        messages=[{"role": "user", "content": "hi"}])
    _out, payload = _stream(monkeypatch, request)
    assert "cache_prompt" not in payload and "id_slot" not in payload
    assert calls == []  # unscoped request is never probed


def test_stream_props_absent_sends_no_slot_fields(monkeypatch):
    request = LLMRequest(
        model="qwen", base_url="http://localhost:1234/v1",
        messages=[{"role": "user", "content": "hi"}],
        conversation_key="conv-a")
    _out, payload = _stream(
        monkeypatch, request, props=OSError("not llama.cpp"))
    assert "cache_prompt" not in payload and "id_slot" not in payload


def test_stream_unknown_slot_count_cache_prompt_only(monkeypatch):
    props = {**PROPS}
    del props["total_slots"]
    request = LLMRequest(
        model="qwen", base_url="http://localhost:8080/v1",
        messages=[{"role": "user", "content": "hi"}],
        conversation_key="conv-a")
    _out, payload = _stream(monkeypatch, request, props=props)
    assert payload["cache_prompt"] is True
    assert "id_slot" not in payload  # server picks; safe degradation


# --- client promotion ----------------------------------------------------------

def _client_request(monkeypatch, profile, props):
    _transport(monkeypatch, {"/props": props})
    registry = MagicMock()
    adapter = registry.get_adapter_for_protocol.return_value
    adapter.stream.side_effect = lambda request: iter(["done"])
    with patch("kitt.adapters.providers.client.resolve_endpoint_credential",
               return_value=None):
        with LLMClient(profile, registry=registry) as client:
            assert list(client.chat_stream(
                [{"role": "user", "content": "inspect"}],
                session_key="conv-a", tool_definitions=DEFS)) == ["done"]
    return adapter.stream.call_args.args[0]


def test_client_promotes_generic_local_to_grammar(monkeypatch):
    profile = ModelProfile(
        backend="local", model="qwen", protocol="openai-compatible",
        base_url="http://localhost:8080/v1",
        supports_tools=False, supports_json=False)
    request = _client_request(monkeypatch, profile, PROPS)
    assert request.structured_action is True
    assert request.response_schema is None  # grammar route, not schema
    assert request.conversation_key and "conv-a" not in request.conversation_key
    assert request.context_window == 8192  # discovered n_ctx caps window


def test_legacy_probe_does_not_raise_an_existing_allocated_context(monkeypatch):
    profile = ModelProfile(
        backend="local", model="qwen", protocol="openai-compatible",
        base_url="http://localhost:8080/v1", supports_tools=False,
        context_window=4096, discovered_context_window=4096, auto_context=True,
    )
    request = _client_request(monkeypatch, profile, PROPS)
    assert request.context_window == 4096


def test_client_no_promotion_when_props_absent(monkeypatch):
    profile = ModelProfile(
        backend="local", model="qwen", protocol="openai-compatible",
        base_url="http://localhost:8080/v1",
        supports_tools=False, supports_json=False)
    request = _client_request(monkeypatch, profile, OSError("refused"))
    assert request.structured_action is False  # text envelope stands


def test_client_hold_release_conversation_cache(monkeypatch):
    _transport(monkeypatch, {"/props": PROPS})
    profile = ModelProfile(
        backend="llamacpp", model="qwen", protocol="llamacpp",
        base_url="http://localhost:8080")
    with patch("kitt.adapters.providers.client.resolve_endpoint_credential",
               return_value=None):
        with LLMClient(profile, registry=MagicMock()) as client:
            assert client.hold_conversation_cache("conv-a") is True
            assert client.release_conversation_cache("conv-a") is True
            assert client.hold_conversation_cache(None) is False


# --- /tokenize + ledger --------------------------------------------------------

def test_tokenize_count_cache_and_fallback(monkeypatch):
    calls = _transport(monkeypatch, {
        "/tokenize": {"tokens": [1, 2, 3, 4, 5]}})
    assert tokenize_count("http://localhost:8080/v1", "hello world") == 5
    assert tokenize_count("http://localhost:8080", "hello world") == 5
    assert len(calls) == 1  # hash cache
    payload = json.loads(calls[0].data.decode())
    assert payload == {"content": "hello world", "add_special": False}

    calls_b = _transport(monkeypatch, {"/tokenize": {"tokens": [1, 2]}})
    assert tokenize_count("http://localhost:8080", "hello world", model="other-model") == 2
    assert len(calls_b) == 1  # distinct model bypasses prior model cache

    clear_probe_cache()
    calls = _transport(monkeypatch, {"/tokenize": OSError("absent")})
    assert tokenize_count("http://localhost:8080", "hello") is None
    assert tokenize_count("http://localhost:8080", "other") is None
    assert len(calls) == 1  # unavailable endpoint not retried per text


def test_ledger_exact_counter_replaces_heuristic_with_fallback():
    seen = []
    ledger = TokenLedger(exact_counter=lambda text: seen.append(text) or 100)
    messages = [{"role": "user", "content": "hello"}]
    assert ledger.estimate_request("system", messages, "schema") == 104
    assert ledger.estimate_request("system", messages, "schema") == 104
    assert len(seen) == 1  # one call per distinct whole-request text

    fallback = TokenLedger(exact_counter=lambda text: None)
    heuristic = TokenLedger()
    assert fallback.estimate_request("system", messages, "schema") == \
        heuristic.estimate_request("system", messages, "schema")

    def boom(text):
        raise OSError("tokenize down")

    assert TokenLedger(exact_counter=boom).estimate_request(
        "system", messages, "schema") == \
        heuristic.estimate_request("system", messages, "schema")
