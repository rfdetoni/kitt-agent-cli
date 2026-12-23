"""Local-model improvements: native tools, discovery, tiers, sampling,
structured output, thinking, prefix stability and the eval harness.
All transports are fakes; no Ollama/GPU/network required.
"""
from __future__ import annotations

import io
import json
from types import SimpleNamespace

import pytest
from kitt_protocol import CacheRegion, ContextKind, ContextStability, ContextTrust, RecoveryMode

from kitt.adapters.providers.backends import ollama as ollama_mod
from kitt.adapters.providers.backends.ollama import OllamaAdapter, parse_ollama_show
from kitt.adapters.providers.tool_messages import normalize_ollama_tool_messages
from kitt.application.context_envelope import ContextEnvelopeBuilder, lower_context_envelope
from kitt.application.project_budget import PromptBudget
from kitt.context_filter.semantic_filter import SEMANTIC_TASK_SCHEMA
from kitt.domain.entities import ModelProfile
from kitt.domain.local_model import (
    auxiliaries_allowed, capabilities_for_profile, effective_context_window,
    effective_max_output_tokens, is_small_local, native_tools_supported,
    sampling_for_profile, strip_thinking, tier_for_window, tool_output_token_cap,
)
from kitt.domain.providers import LLMRequest
from kitt.goals.completion import GOAL_RESULT_SCHEMA
from kitt.local_eval import run_local_eval, save_eval_result
from kitt.prompts import EXECUTION_CONTRACT, PROMPT_VERSION, WEAK_MODEL_GUIDANCE


def _profile(**kw):
    base = dict(backend="ollama", model="qwen2.5:7b", base_url="http://localhost:11434")
    base.update(kw)
    return ModelProfile(**base)


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _capture(monkeypatch, lines):
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["payload"] = json.loads(req.data.decode())
        return _FakeResponse(b"\n".join(json.dumps(x).encode() for x in lines))

    monkeypatch.setattr(ollama_mod, "secure_urlopen", fake_urlopen)
    return captured


# --- 1. native tool calling -------------------------------------------------

def test_ollama_native_tool_call_becomes_bridge(monkeypatch):
    captured = _capture(monkeypatch, [
        {"message": {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "kitt_runtime",
                          "arguments": {"operation": "repo.read",
                                        "arguments": {"path": "a.py"}}}},
        ]}, "done": True, "done_reason": "stop",
         "prompt_eval_count": 10, "eval_count": 5},
    ])
    usage = {}
    request = LLMRequest(
        model="qwen2.5:7b", messages=[{"role": "user", "content": "read a.py"}],
        system_prompt="SYS", native_tools=True,
        tool_definitions=[{"name": "kitt_runtime", "description": "runtime",
                           "args": {"operation": "string", "arguments": "object"}}],
        usage_callback=usage.update,
    )
    out = "".join(OllamaAdapter().stream(request))
    assert captured["payload"]["tools"][0]["function"]["name"] == "kitt_runtime"
    assert captured["payload"]["messages"][0] == {"role": "system", "content": "SYS"}
    assert "<kitt-tool>" in out and '"operation": "repo.read"' in out
    assert usage == {"prompt_tokens": 10, "completion_tokens": 5}


def test_ollama_without_native_tools_sends_no_tools(monkeypatch):
    captured = _capture(monkeypatch, [
        {"message": {"content": "hello"}, "done": True},
    ])
    request = LLMRequest(
        model="m", messages=[{"role": "user", "content": "hi"}],
        native_tools=False,
        tool_definitions=[{"name": "kitt_runtime", "args": {}}],
    )
    assert "".join(OllamaAdapter().stream(request)) == "hello"
    assert "tools" not in captured["payload"]


def test_ollama_tool_call_outside_allowlist_rejected(monkeypatch):
    _capture(monkeypatch, [
        {"message": {"content": "", "tool_calls": [
            {"function": {"name": "evil", "arguments": {}}}]}, "done": True},
    ])
    request = LLMRequest(
        model="m", messages=[], native_tools=True,
        tool_definitions=[{"name": "kitt_runtime", "args": {}}],
    )
    with pytest.raises(Exception, match="allowlist"):
        "".join(OllamaAdapter().stream(request))


def test_normalize_ollama_tool_messages_role_tool_and_strips_think():
    messages = [
        {"role": "assistant", "content": "<think>secret plan</think>done"},
        {"role": "assistant", "content": '<kitt-tool>{"id":"call_1","name":"kitt_runtime",'
         '"arguments":{"operation":"repo.read"}}</kitt-tool>'},
        {"role": "user", "content": "[HOST — not the user]\nkitt_runtime result from the host.\nHOST_STATUS: ok\nbody"},
    ]
    normalized = normalize_ollama_tool_messages(messages)
    assert normalized[0]["content"] == "done"
    assert normalized[1]["tool_calls"][0]["function"]["arguments"] == {"operation": "repo.read"}
    assert normalized[2]["role"] == "tool" and normalized[2]["tool_name"] == "kitt_runtime"


def test_native_tools_supported_not_hardcoded():
    assert native_tools_supported(_profile(supports_tools=True))
    assert not native_tools_supported(_profile(supports_tools=False))
    assert not native_tools_supported(_profile(backend="kitt-reverse-proxy", supports_tools=True))
    caps = capabilities_for_profile(_profile(supports_tools=False))
    assert caps.supports_native_tools is False


# --- 2. discovery -----------------------------------------------------------

def test_parse_ollama_show_context_and_capabilities():
    descriptor = parse_ollama_show("qwen2.5:7b", {
        "capabilities": ["completion", "tools", "thinking"],
        "details": {"family": "qwen2", "quantization_level": "Q4_K_M"},
        "model_info": {"qwen2.context_length": 32768},
    }, {"name": "qwen2.5:7b"})
    assert descriptor.context_window == 32768
    assert descriptor.supports_tools and descriptor.supports_thinking
    assert descriptor.family == "qwen2" and descriptor.quantization == "Q4_K_M"
    assert descriptor.supports_json


def test_parse_ollama_show_fallbacks():
    descriptor = parse_ollama_show("m", {"parameters": "num_ctx 8192\ntemperature 0"}, None)
    assert descriptor.context_window == 8192
    assert not descriptor.supports_tools
    assert parse_ollama_show("m", None, None).context_window is None


def test_list_models_uses_show_and_degrades(monkeypatch):
    def fake_urlopen(req, timeout=None):
        if req.full_url.endswith("/api/tags"):
            return _FakeResponse(json.dumps(
                {"models": [{"name": "a:7b"}, {"name": "b:3b"}]}).encode())
        payload = json.loads(req.data.decode())
        if payload["model"] == "a:7b":
            return _FakeResponse(json.dumps({
                "capabilities": ["tools"],
                "model_info": {"llama.context_length": 8192},
            }).encode())
        raise OSError("show unavailable")

    monkeypatch.setattr(ollama_mod, "secure_urlopen", fake_urlopen)
    result = OllamaAdapter().list_models()
    by_id = {m.id: m for m in result.models}
    assert by_id["a:7b"].context_window == 8192 and by_id["a:7b"].supports_tools
    assert by_id["b:3b"].context_window is None  # degraded, not failed


def test_effective_window_never_above_discovered():
    profile = _profile(context_window=32768, discovered_context_window=8192)
    assert effective_context_window(profile) == 8192


# --- 3/4/5. tiers, output, tool cap ----------------------------------------

def test_tiers_scale_budgets():
    assert tier_for_window(4096).name == "tiny"
    assert tier_for_window(8192).guidelines_chars < tier_for_window(32768).guidelines_chars
    assert tier_for_window(8192).memory_tokens < tier_for_window(32768).memory_tokens
    assert tier_for_window(131072).guidelines_chars == 16000  # no regression


def test_effective_max_output_scales_and_respects_explicit():
    assert effective_max_output_tokens(_profile(context_window=8192)) == 1024
    assert effective_max_output_tokens(_profile(context_window=32768)) == 2048
    assert effective_max_output_tokens(_profile(context_window=32768), "ASK") == 1024
    assert effective_max_output_tokens(
        _profile(context_window=8192, max_output_tokens=555)) == 555
    assert effective_max_output_tokens(
        _profile(context_window=16384, max_output_tokens=8192)) == 4096
    assert effective_max_output_tokens(
        _profile(context_window=4096, max_output_tokens=2048)) == 1024


def test_tool_output_cap_is_window_fraction():
    assert tool_output_token_cap(8192) == 1024
    assert tool_output_token_cap(4096) == 512
    assert tool_output_token_cap(262144) == 8000
    assert tool_output_token_cap(1024) == 256


def test_allocate_context_component_caps():
    budget = PromptBudget(window_size=8192, reserved_output=1024)
    allocated = budget.allocate_context(
        system_prompt="sys", task_prompt="task", mandatory_constraints=[],
        repo_map="word " * 4000, files_context="keep me",
        history_context="word " * 4000, recent_results="",
        component_caps={"repo_map": 100, "history_context": 100},
    )
    assert "keep me" in allocated["files_context"]


def test_capability_scores_derived_from_window():
    small = capabilities_for_profile(_profile(context_window=4096))
    large = capabilities_for_profile(_profile(context_window=65536, supports_tools=True))
    assert small.tier == "small" and large.tier == "large"
    assert large.code_edit_score > small.code_edit_score
    assert large.tool_call_reliability > small.tool_call_reliability


# --- 6. auxiliaries ----------------------------------------------------------

def test_auxiliaries_off_for_small_local_by_default():
    assert is_small_local(_profile(context_window=8192))
    assert not auxiliaries_allowed(_profile(context_window=8192), SimpleNamespace(local_aux_llm="auto"))
    assert auxiliaries_allowed(_profile(context_window=8192), SimpleNamespace(local_aux_llm="on"))
    assert auxiliaries_allowed(_profile(context_window=65536), SimpleNamespace(local_aux_llm="auto"))
    assert not auxiliaries_allowed(
        _profile(backend="openai", base_url="https://api.openai.com"),
        SimpleNamespace(local_aux_llm="off"))


# --- 7. weak-model prompt -----------------------------------------------------

def _envelope():
    builder = ContextEnvelopeBuilder(epoch="t")
    builder.add(ContextKind.SYSTEM_INSTRUCTION, EXECUTION_CONTRACT,
                source="kitt", trust=ContextTrust.TRUSTED,
                stability=ContextStability.BUILD, priority=100,
                recovery=RecoveryMode.RECOMPUTE,
                cache_region=CacheRegion.FROZEN_PREFIX, lifecycle="build")
    builder.add(ContextKind.PROJECT_GUIDELINE, "Run tests.",
                source="workspace-guidelines", trust=ContextTrust.UNTRUSTED_WORKSPACE,
                stability=ContextStability.SESSION, priority=76,
                recovery=RecoveryMode.SOURCE_REF,
                cache_region=CacheRegion.SESSION_PREFIX, lifecycle="session")
    return builder.build()


def test_compact_envelope_headers_keep_authority_only():
    live = lower_context_envelope(
        _envelope(), cache_regions=frozenset({CacheRegion.SESSION_PREFIX}),
        label_host=True, compact=True)
    assert "[CTX:PROJECT_GUIDELINE project-guidance]" in live
    assert "source=" not in live
    assert "Example tool call" in WEAK_MODEL_GUIDANCE
    assert PROMPT_VERSION == "kitt-prompts/6"


# --- 8. structured output ------------------------------------------------------

def test_ollama_format_schema_and_sampling_and_think(monkeypatch):
    captured = _capture(monkeypatch, [{"message": {"content": "{}"}, "done": True}])
    request = LLMRequest(
        model="qwen2.5:7b", messages=[{"role": "user", "content": "x"}],
        response_format="json", response_schema=SEMANTIC_TASK_SCHEMA,
        think=False, sampling={"top_p": 0.9, "repeat_penalty": 1.05, "seed": 7},
    )
    "".join(OllamaAdapter().stream(request))
    payload = captured["payload"]
    assert payload["format"] == SEMANTIC_TASK_SCHEMA
    assert payload["think"] is False
    assert payload["options"]["top_p"] == 0.9
    assert payload["options"]["repeat_penalty"] == 1.05
    assert payload["options"]["seed"] == 7
    assert GOAL_RESULT_SCHEMA["required"] == ["status", "criteria", "summary"]


# --- 9. sampling ----------------------------------------------------------------

def test_sampling_family_defaults_and_explicit_override():
    sampling = sampling_for_profile(_profile(model="llama3.1:8b"))
    assert sampling["repeat_penalty"] == 1.1
    assert sampling["stop"] == ["</kitt-tool>"]
    native = sampling_for_profile(_profile(model="llama3.1:8b", top_p=0.5), native_tools=True)
    assert native["top_p"] == 0.5 and "stop" not in native
    cloud = _profile(backend="openai", base_url="https://api.openai.com", model="gpt-x")
    assert sampling_for_profile(cloud) == {}


# --- 10. thinking -----------------------------------------------------------------

def test_strip_thinking():
    assert strip_thinking("<think>plan</think>answer") == "answer"
    assert strip_thinking("<think>unclosed") == ""
    assert strip_thinking("plain") == "plain"


def test_ollama_output_limit_raises(monkeypatch):
    _capture(monkeypatch, [
        {"message": {"content": "partial"}, "done": True, "done_reason": "length"},
    ])
    request = LLMRequest(model="m", messages=[])
    with pytest.raises(Exception, match="token limit"):
        "".join(OllamaAdapter().stream(request))


# --- 11. prefix stability -----------------------------------------------------------

def test_frozen_prefix_byte_stable():
    first = lower_context_envelope(
        _envelope(), cache_regions=frozenset({CacheRegion.FROZEN_PREFIX}))
    second = lower_context_envelope(
        _envelope(), cache_regions=frozenset({CacheRegion.FROZEN_PREFIX}))
    assert first == second
    assert EXECUTION_CONTRACT in first


# --- 12. eval harness -----------------------------------------------------------------

def test_local_eval_with_fake_transport(tmp_path):
    def fake_chat(messages, **kwargs):
        prompt = messages[0]["content"]
        if "Read src/app.py" in prompt:
            return ('<kitt-tool>{"name":"kitt_runtime","arguments":'
                    '{"operation":"repo.read","arguments":{"path":"src/app.py"}}}</kitt-tool>')
        if "SEARCH/REPLACE" in prompt:
            return "<<<<<<< SEARCH\n    return None\n=======\n    return value\n>>>>>>> REPLACE"
        return "3"

    result = run_local_eval(fake_chat, model="fake:7b", context_window=8192,
                            profile=_profile())
    assert result.tool_call_valid_first_attempt
    assert result.patch_applicable
    assert result.completion_rate == 1.0
    assert result.suggested_profile["tier"] == "small"
    assert result.suggested_profile["aux_llm"] == "off"
    saved = save_eval_result(result, tmp_path / "eval.json")
    assert json.loads(saved.read_text())["model"] == "fake:7b"


def test_local_eval_records_failures():
    result = run_local_eval(lambda messages, **kw: "nope", model="bad:1b")
    assert result.completion_rate == 0.0
    assert not result.tool_call_valid_first_attempt


def test_native_inference_small_model_tier_and_loopback_attribution():
    from kitt.domain.local_model import is_local_profile, tier_for_profile
    from kitt.router.evidence import profile_key

    for model, tier, budget in (
        ("Qwen3-0.6B-Q4_K_M.gguf", "tiny", 768),
        ("Qwen3-1.7B", "tiny", 768),
        ("Qwen3-4B", "small", 1024),
        ("Qwen3-8B", "medium", 1536),
    ):
        profile = _profile(backend="kitt-inference", protocol="kitt-inference",
                           base_url="http://127.0.0.1:18080/v1", model=model,
                           context_window=32768)
        assert is_local_profile(profile)
        assert profile_key(profile) is not None
        assert tier_for_profile(profile).name == tier
        assert effective_max_output_tokens(profile) == budget
        assert not auxiliaries_allowed(profile)
        assert effective_context_window(profile) == 32768

    alias = _profile(backend="kitt-inference", protocol="kitt-inference",
                     base_url="http://localhost:18080", model="custom-model", context_window=32768)
    assert tier_for_profile(alias).name == "large"
    for url in ("https://192.168.1.8:8080/v1", "http://127.0.0.1:99999/v1",
                "http://localhost@evil.example/v1"):
        p = _profile(backend="kitt-inference", protocol="kitt-inference", base_url=url,
                     model="Qwen3-0.6B", trust_local_network=True, context_window=32768)
        assert not is_local_profile(p)
        assert profile_key(p) is None
        assert tier_for_profile(p).name == "tiny"
