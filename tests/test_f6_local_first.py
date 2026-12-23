"""F6 local-first: tiny contract, economic warm, approval hold, gates."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from kitt.adapters.providers.client import LLMClient, clear_warm_registry
from kitt.core.tool_approval import hold_pending_cache, release_pending_cache
from kitt.domain.entities import ModelProfile
from kitt.domain.local_model import warm_decision
from kitt.metrics.gain_report import render_gain, run_local_gates
from kitt.prompts import (
    WEAK_MODEL_GUIDANCE,
    WEAK_MODEL_GUIDANCE_STRUCTURED,
    render_weak_model_guidance,
)


# --- tiny tier contract -------------------------------------------------------

def test_tiny_guidance_is_schema_plus_one_example():
    structured = render_weak_model_guidance("tiny", structured=True)
    assert structured.startswith('Reply only {"actions":[{"operation":"<op>"')
    assert structured.count("Example:") == 1
    assert '"final_response"' in structured
    assert "Never invent" in structured
    assert "How to work" not in structured
    # The canonical example is a valid action envelope.
    example = structured.split("Example: ", 1)[1]
    assert json.loads(example)["actions"][0]["operation"] == "repo.read"

    text = render_weak_model_guidance("tiny")
    assert text.startswith('One <kitt-tool>{"name":"kitt_runtime"')
    assert text.count("Example:") == 1
    assert "Never invent" in text
    assert len(text) < len(WEAK_MODEL_GUIDANCE)
    assert len(structured) < len(WEAK_MODEL_GUIDANCE_STRUCTURED)


def test_non_tiny_tiers_keep_numbered_guidance():
    for tier in ("small", "medium", "large", "xlarge"):
        assert render_weak_model_guidance(tier) == WEAK_MODEL_GUIDANCE
        assert render_weak_model_guidance(tier, structured=True) == \
            WEAK_MODEL_GUIDANCE_STRUCTURED
    assert "How to work:" in WEAK_MODEL_GUIDANCE


# --- warm economics -----------------------------------------------------------

def test_warm_decision_formula():
    cold = warm_decision(prefix_tokens=600)
    assert cold.should_warm
    assert cold.expected_miss_cost == pytest.approx(480.0)
    assert cold.warm_cost == pytest.approx(92.0)
    # Tiny prefix: fixed call cost dominates.
    assert not warm_decision(prefix_tokens=40).should_warm
    # Already resident: miss probability too low to pay.
    assert not warm_decision(prefix_tokens=600, miss_probability=0.05).should_warm
    # Session unlikely to send: preload would be wasted.
    assert not warm_decision(prefix_tokens=600, use_probability=0.2).should_warm
    assert not warm_decision(prefix_tokens=0).should_warm


def _ollama_client():
    return LLMClient(ModelProfile(
        backend="ollama", model="qwen3:8b",
        base_url="http://localhost:11434", protocol="ollama-chat",
        context_window=8192))


@pytest.fixture(autouse=True)
def _clean_warm_registry():
    clear_warm_registry()
    yield
    clear_warm_registry()


def test_warm_ollama_preloads_once_without_user_content():
    calls = []
    client = _ollama_client()
    result = client.warm_session_cache(
        "conv-a", background=False,
        transport=lambda url, payload, headers, timeout: calls.append(
            (url, payload, timeout)))
    assert result["warmed"] is True
    assert len(calls) == 1
    url, payload, timeout = calls[0]
    assert url.endswith("/api/generate")
    assert payload["prompt"] == ""  # model load only, no user content
    assert payload["keep_alive"] == "30m"  # extended residency
    assert timeout <= 2.0
    # Same session again: no second call. New session, model resident:
    # economics says no.
    again = client.warm_session_cache(
        "conv-a", background=False,
        transport=lambda *a: calls.append(a))
    assert again["warmed"] is False
    other = client.warm_session_cache(
        "conv-b", background=False,
        transport=lambda *a: calls.append(a))
    assert other["warmed"] is False
    assert len(calls) == 1


def test_warm_skips_when_not_economic_and_never_raises():
    calls = []
    client = _ollama_client()
    result = client.warm_session_cache(
        "conv-a", prefix_tokens=10, background=False,
        transport=lambda *a: calls.append(a))
    assert result["warmed"] is False and not calls

    def boom(*_args):
        raise ConnectionError("server down")

    clear_warm_registry()
    result = client.warm_session_cache(
        "conv-a", background=False, transport=boom)
    assert result["warmed"] is True  # attempted, failure swallowed

    cloud = LLMClient(ModelProfile(
        backend="openai", model="gpt-x",
        base_url="https://api.openai.com", context_window=32768))
    assert cloud.warm_session_cache(
        "conv-a", background=False,
        transport=lambda *a: calls.append(a))["warmed"] is False
    assert not calls


def test_warm_llamacpp_ping_carries_only_host_prefix(monkeypatch):
    from kitt.adapters.providers.backends import local_server

    monkeypatch.setattr(
        local_server, "probe_llamacpp",
        lambda base_url, api_key=None: SimpleNamespace(total_slots=2))
    calls = []
    client = LLMClient(ModelProfile(
        backend="llamacpp", model="qwen3-8b",
        base_url="http://localhost:8080", context_window=8192))
    result = client.warm_session_cache(
        "conv-a", prefix_text="HOST FROZEN PREFIX", prefix_tokens=600,
        background=False,
        transport=lambda url, payload, headers, timeout: calls.append(
            (url, payload)))
    assert result["warmed"] is True
    url, payload = calls[0]
    assert url.endswith("/v1/chat/completions")
    assert payload["max_tokens"] == 1
    assert payload["cache_prompt"] is True
    assert isinstance(payload["id_slot"], int)
    contents = [m["content"] for m in payload["messages"]]
    assert contents == ["HOST FROZEN PREFIX", "."]


# --- approval cache hold ------------------------------------------------------

def test_pending_cache_hold_release_paired_and_idempotent():
    events = []
    client = SimpleNamespace(
        hold_conversation_cache=lambda key: events.append(("hold", key)) or True,
        release_conversation_cache=lambda key: events.append(("release", key)))
    processor = SimpleNamespace(execution_client=client)
    hold_pending_cache(processor, "turn-1", "conv-a")
    hold_pending_cache(processor, "turn-1", "conv-a")  # no double hold
    release_pending_cache(processor, "turn-1")
    release_pending_cache(processor, "turn-1")  # unpaired release: no-op
    release_pending_cache(processor, "turn-unknown")
    assert events == [("hold", "conv-a"), ("release", "conv-a")]

    # No client / failing client never breaks approval.
    hold_pending_cache(SimpleNamespace(execution_client=None), "t", "c")
    broken = SimpleNamespace(
        execution_client=SimpleNamespace(
            hold_conversation_cache=lambda key: 1 / 0))
    hold_pending_cache(broken, "t", "c")
    release_pending_cache(broken, "t")


# --- gates --------------------------------------------------------------------

def _fake_bench(*, malformed=0, packed_input=None):
    # Measured shell-route (restricted) and text-route packed values.
    def run(input_tokens, prefill_tokens):
        return {
            "main_turn": {"prefix_stable_within_turn": True,
                          "prefix_sha256": ["a" * 64],
                          "malformed_frames": malformed},
            "discovery_packed": {
                "prefix_stable_within_turn": True,
                "prefix_sha256": ["a" * 64],
                "input_tokens_total": (
                    packed_input if packed_input is not None
                    else input_tokens),
                "prefill_charged_total": prefill_tokens,
                "malformed_frames": 0},
            "tiny": {"restricted_packed": {"malformed_frames": 0}},
            "rustingstrata": {
                "restricted_packed": {"malformed_frames": 0},
                "think_preserved_prefill_total": 411,
                "think_stripped_prefill_total": 593,
                "parked_evictions": 0,
                "id_slot_sent": False},
        }
    return {"restricted": run(6_947, 3_603), "text": run(10_784, 4_794),
            "tight_budget_prefix_hashes": {"restricted": ["a"], "text": ["b"]}}


def _fake_startup(**overrides):
    startup = {
        "composition": {"kitt_modules": 3},
        "build": {"kitt_modules": 289, "interface_modules": 0,
                  "dreaming_modules": 0, "extension_modules": 0,
                  "prompt_toolkit": False},
        "help": {"wall_ms": 89.0, "kitt_modules": 10},
    }
    startup.update(overrides)
    return startup


def test_local_gates_pass_and_fail():
    report = run_local_gates(
        benchmark_runner=lambda: _fake_bench(),
        startup_runner=lambda: _fake_startup())
    assert report["ok"], report
    assert {g["name"] for g in report["gates"]} >= {
        "prefix_hash_stable", "restricted_malformed_frames",
        "runtime_build_no_optional_subsystems", "cli_help_wall_ms"}

    bad = run_local_gates(
        benchmark_runner=lambda: _fake_bench(malformed=1, packed_input=99_999),
        startup_runner=lambda: _fake_startup(
            build={"kitt_modules": 400, "interface_modules": 2,
                   "dreaming_modules": 0, "extension_modules": 0,
                   "prompt_toolkit": True}))
    assert not bad["ok"]
    failed = {g["name"] for g in bad["gates"] if not g["ok"]}
    assert {"restricted_malformed_frames", "restricted_packed_input_tokens",
            "runtime_build_kitt_modules",
            "runtime_build_no_optional_subsystems"} <= failed


def test_gain_gates_mode_is_explicit(monkeypatch):
    import kitt.metrics.gain_report as gain_report

    monkeypatch.setattr(
        gain_report, "run_local_gates",
        lambda **kw: {"ok": True, "gates": []})
    assert "gates" in render_gain(SimpleNamespace(), "conv", "gates")
    assert "Usage: /gain" in render_gain(SimpleNamespace(), "conv", "bogus")


@pytest.mark.parametrize("window, expected_warms", [(4096, 0), (8192, 0), (32768, 1)])
def test_imminent_turn_skips_warm_for_small_local_model(tmp_path, window, expected_warms):
    from dataclasses import asdict

    from kitt.composition.turn import build_turn_processor
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.core.turn_command import TurnCommand
    from kitt.domain.providers import FinalResponse
    from tests.test_shell_wire import Client

    client = Client([FinalResponse("Done.")], wire_format="json")
    client.profile = ModelProfile(
        backend="local", protocol="openai-compatible", model="fixture",
        base_url="http://127.0.0.1:1234/v1", context_window=window,
        supports_json=True, supports_tools=True, wire_format="json",
    )
    calls = []
    client.warm_session_cache = lambda **kwargs: calls.append(kwargs)
    profile = asdict(client.profile)
    (tmp_path / ".kitt-router.json").write_text(json.dumps({
        "profiles": {"context": profile, "execute": profile},
        "routing": {"chat": "execute", "context-gather": "execute"},
    }), encoding="utf-8")
    processor = build_turn_processor(
        root_dir=str(tmp_path), execution_client=client, context_client=client,
        config=RuntimeConfig(history_enabled=False, persistence_enabled=False, semantic_mode="local"),
    )
    try:
        list(processor.run_turn(TurnCommand("conv", "What is 2+2?", no_history=True)))
        assert len(client.requests) == 1
        assert len(calls) == expected_warms
    finally:
        processor.close()
        processor.registry.close()
