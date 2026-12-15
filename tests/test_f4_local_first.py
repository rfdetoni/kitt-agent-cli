"""F4 local-first: persisted calibration, on-demand num_ctx, think-off.

All transports are fakes; no Ollama/GPU/network required.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from kitt.adapters.providers.backends import ollama as ollama_mod
from kitt.adapters.providers.backends.ollama import OllamaAdapter
from kitt.adapters.providers.client import LLMClient, clear_num_ctx_stabilization
from kitt.adapters.providers.tool_messages import (
    normalize_ollama_tool_messages,
    normalize_native_tool_messages,
)
from kitt.core.calibration_store import (
    MIN_SAMPLES,
    CalibrationStore,
    calibration_key,
)
from kitt.application.token_ledger import TokenLedger
from kitt.domain.entities import ModelProfile
from kitt.domain.local_model import (
    default_think,
    on_demand_context_window,
    strip_thinking,
)
from kitt.domain.providers import LLMRequest

DEFS = [{"name": "kitt_runtime", "description": "runtime",
         "args": {"operation": "string", "arguments": "object"}}]


@pytest.fixture(autouse=True)
def _clean_num_ctx():
    clear_num_ctx_stabilization()
    yield
    clear_num_ctx_stabilization()


def _profile(**kw):
    base = dict(
        backend="ollama", model="qwen3:8b",
        base_url="http://localhost:11434", protocol="ollama-chat",
        context_window=32768, discovered_context_window=32768,
        supports_tools=True, supports_json=True, supports_thinking=True,
        quantization="Q4_K_M",
    )
    base.update(kw)
    return ModelProfile(**base)


def _client_requests(monkeypatch, profile, calls):
    """Run chat_stream calls through a fake adapter; return LLMRequests."""
    registry = MagicMock()
    adapter = registry.get_adapter_for_protocol.return_value
    seen = []

    def stream(request):
        seen.append(request)
        return iter(["done"])

    adapter.stream.side_effect = stream
    with patch(
        "kitt.adapters.providers.client.resolve_endpoint_credential",
        return_value=None,
    ), patch(
        "kitt.adapters.providers.backends.local_server.probe_llamacpp",
        return_value=None,
    ):
        with LLMClient(profile, registry=registry) as client:
            for kwargs in calls:
                messages = kwargs.pop(
                    "messages", [{"role": "user", "content": "inspect"}]
                )
                assert list(client.chat_stream(messages, **kwargs)) == ["done"]
    return seen


# --- F4.1 persisted calibration --------------------------------------------


def test_calibration_persists_between_sessions(tmp_path):
    path = tmp_path / "calibration" / "token-calibration.json"
    key = calibration_key("ollama", "http://localhost:11434", "qwen3:8b", "Q4_K_M")
    store = CalibrationStore(path)
    for factor in (1.30, 1.36, 1.33):
        store.record(key, factor)
    # New "session": fresh objects over the same store file.
    reopened = CalibrationStore(path)
    assert reopened.trusted_factor(key) == pytest.approx(1.33)
    ledger = TokenLedger()
    ledger.configure(reopened.trusted_factor(key))
    assert ledger.calibration_factor == pytest.approx(1.33)
    payload = json.loads(path.read_text())
    entry = payload[key]
    assert set(entry) == {"samples", "count", "updated_at"}
    assert entry["count"] == 3


def test_calibration_needs_min_samples_and_outlier_cannot_poison(tmp_path):
    path = tmp_path / "cal.json"
    key = calibration_key("ollama", "", "m", "Q8_0")
    store = CalibrationStore(path)
    store.record(key, 1.2)
    store.record(key, 1.25)
    assert store.trusted_factor(key) is None  # below MIN_SAMPLES
    # Out-of-sane-range samples are discarded outright.
    assert store.record(key, 9.9) is None
    assert store.record(key, 0.01) is None
    store.record(key, 1.22)
    assert store.trusted_factor(key) == pytest.approx(1.22)
    # An in-range outlier moves the median barely, never to itself.
    store.record(key, 2.0)
    store.record(key, 2.0)
    assert store.trusted_factor(key) == pytest.approx(1.25)
    assert MIN_SAMPLES == 3


def test_calibration_key_separates_model_and_quantization(tmp_path):
    path = tmp_path / "cal.json"
    store = CalibrationStore(path)
    q4 = calibration_key("ollama", "http://localhost:11434", "qwen3:8b", "Q4_K_M")
    q8 = calibration_key("ollama", "http://localhost:11434", "qwen3:8b", "Q8_0")
    other = calibration_key("ollama", "http://localhost:11434", "llama3:8b", "Q4_K_M")
    no_quant = calibration_key("ollama", "http://localhost:11434", "qwen3:8b", None)
    assert len({q4, q8, other, no_quant}) == 4
    for _ in range(3):
        store.record(q4, 1.4)
    assert store.trusted_factor(q4) == pytest.approx(1.4)
    assert store.trusted_factor(q8) is None
    assert store.trusted_factor(other) is None
    assert store.trusted_factor(no_quant) is None


def test_calibration_store_degrades_on_garbled_file(tmp_path):
    path = tmp_path / "cal.json"
    path.write_text("{not json")
    path.chmod(0o600)
    store = CalibrationStore(path)
    key = calibration_key("ollama", "", "m")
    assert store.trusted_factor(key) is None
    disabled = CalibrationStore(path, persistence_enabled=False)
    assert disabled.trusted_factor(key) is None
    assert disabled.record(key, 1.3) is None


def test_new_conversation_starts_calibrated_from_store(tmp_path):
    from kitt.composition.turn import build_turn_processor
    from kitt.core.runtime_config import RuntimeConfig

    path = tmp_path / "cal.json"
    profile = _profile()
    processor = build_turn_processor(
        str(tmp_path), config=RuntimeConfig(persistence_enabled=False)
    )
    processor._calibration_store_path = str(path)
    try:
        store = processor._calibration_store()
        for factor in (1.30, 1.36, 1.33):
            store.record(processor._calibration_key(profile), factor)
        # Brand-new conversation id: no per-conversation event exists.
        ledger = processor._calibrated_token_ledger(profile, "brand-new-conv")
        assert ledger.calibration_factor == pytest.approx(1.33)
        # A different quantization of the same model does not inherit it.
        other = processor._calibrated_token_ledger(
            _profile(quantization="Q8_0"), "brand-new-conv"
        )
        assert other.calibration_factor == 1.0
    finally:
        processor.close()
        processor.registry.close()


# --- F4.2 on-demand num_ctx --------------------------------------------------


def test_on_demand_window_math():
    # projection + reserve, rounded up in 2k steps
    assert on_demand_context_window(32768, 1039, 2048) == 4096
    assert on_demand_context_window(32768, 2048, 0) == 2048
    assert on_demand_context_window(32768, 2049, 0) == 4096
    # never below need, never above the effective window
    assert on_demand_context_window(8192, 7000, 1024) == 8192
    assert on_demand_context_window(8192, 9000, 1024) == 8192
    # sane floor; tiny windows stay whole
    assert on_demand_context_window(32768, 10, 10) == 2048
    assert on_demand_context_window(1024, 10, 10) == 1024
    # no projection -> full window (no invented second estimate)
    assert on_demand_context_window(32768, None, 2048) == 32768
    assert on_demand_context_window(32768, 0, 2048) == 32768


def test_client_sends_on_demand_num_ctx_and_stabilizes_per_turn(monkeypatch):
    profile = _profile()
    meta = {"turn_id": "turn-1", "conversation_id": "conv-1"}
    requests = _client_requests(monkeypatch, profile, [
        # round 1: small projection -> stepped-down window
        dict(tool_definitions=DEFS, projected_input_tokens=1039,
             request_metadata=meta),
        # round 2: projection shrank (receipts) -> value must not shrink
        dict(tool_definitions=DEFS, projected_input_tokens=500,
             request_metadata=meta),
        # round 3: projection grew past the step -> grows, capped by need
        dict(tool_definitions=DEFS, projected_input_tokens=9000,
             request_metadata=meta),
        # new turn may shrink again
        dict(tool_definitions=DEFS, projected_input_tokens=1039,
             request_metadata={"turn_id": "turn-2", "conversation_id": "conv-1"}),
        # no projection: full effective window
        dict(tool_definitions=DEFS,
             request_metadata={"turn_id": "turn-3", "conversation_id": "conv-1"}),
    ])
    windows = [r.context_window for r in requests]
    reserve = requests[0].max_output_tokens
    first = on_demand_context_window(32768, 1039, reserve)
    assert windows[0] == first < 32768
    assert windows[1] == windows[0]  # stable intra-turn (grow-only)
    assert windows[2] == on_demand_context_window(32768, 9000, reserve)
    assert windows[2] >= 9000 + reserve
    assert windows[3] == first  # new turn shrinks again
    assert windows[4] == 32768


def test_ollama_payload_carries_on_demand_num_ctx(monkeypatch):
    captured = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def __iter__(self):
            yield json.dumps(
                {"message": {"content": "ok"}, "done": True}
            ).encode()

    def fake_urlopen(req, timeout=None):
        captured["payload"] = json.loads(req.data.decode())
        return _Resp()

    monkeypatch.setattr(ollama_mod, "secure_urlopen", fake_urlopen)
    request = LLMRequest(
        model="qwen3:8b", messages=[{"role": "user", "content": "x"}],
        context_window=4096, max_output_tokens=1024, think=False,
    )
    assert "".join(OllamaAdapter().stream(request)) == "ok"
    assert captured["payload"]["options"]["num_ctx"] == 4096
    assert captured["payload"]["think"] is False


# --- F4.3 think-off action rounds --------------------------------------------


def test_default_think_tiers_and_capability():
    small = _profile(context_window=8192, discovered_context_window=8192)
    tiny = _profile(context_window=4096, discovered_context_window=4096)
    medium = _profile(context_window=16384, discovered_context_window=16384)
    assert default_think(small, action_round=True) is False
    assert default_think(tiny, action_round=True) is False
    # larger tier: server default stands
    assert default_think(medium, action_round=True) is None
    # no discovered thinking capability: never send think on action rounds
    plain = _profile(context_window=8192, discovered_context_window=8192,
                     supports_thinking=False)
    assert default_think(plain, action_round=True) is None
    # final synthesis (no tools) on small local: historical think=False
    assert default_think(small, action_round=False) is False
    # cloud untouched
    cloud = _profile(backend="openai", base_url="https://api.openai.com",
                     context_window=8192, discovered_context_window=8192)
    assert default_think(cloud, action_round=True) is None


def test_client_think_false_on_action_rounds_explicit_wins(monkeypatch):
    small = _profile(context_window=8192, discovered_context_window=8192)
    requests = _client_requests(monkeypatch, small, [
        dict(tool_definitions=DEFS),               # action round -> False
        dict(tool_definitions=DEFS, think=True),   # explicit caller wins
        dict(),                                    # synthesis/simple -> False
    ])
    assert [r.think for r in requests] == [False, True, False]

    # Explicit profile config is respected on action rounds too.
    configured = _profile(context_window=8192, discovered_context_window=8192,
                          think=True)
    requests = _client_requests(monkeypatch, configured, [
        dict(tool_definitions=DEFS),
    ])
    assert requests[0].think is True


def test_thinking_never_reenters_history(monkeypatch):
    history = [
        {"role": "user", "content": "fix it"},
        {"role": "assistant",
         "content": "<think>secret plan tokens</think>working"},
        {"role": "user", "content": "continue"},
    ]
    # Wire normalization (native-tool routes).
    for normalize in (normalize_ollama_tool_messages,
                      normalize_native_tool_messages):
        normalized = normalize([dict(m) for m in history])
        assert all("<think>" not in str(m.get("content") or "")
                   for m in normalized)
    # Client boundary (text route, no tool definitions): stripped copy,
    # caller history untouched.
    requests = _client_requests(monkeypatch, _profile(), [
        dict(messages=[dict(m) for m in history]),
    ])
    sent = requests[0].messages
    assert all("<think>" not in str(m.get("content") or "") for m in sent)
    assert sent[1]["content"] == "working"
    assert "<think>" in history[1]["content"]
    assert strip_thinking("<think>x</think>done") == "done"
