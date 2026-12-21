from __future__ import annotations

import json
import urllib.error
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from kitt.adapters.providers.backends import ollama as ollama_mod
from kitt.adapters.providers.backends import openai_chat
from kitt.adapters.providers.backends.ollama import OllamaAdapter
from kitt.adapters.providers.backends.openai_chat import OpenAIChatAdapter
from kitt.adapters.providers.client import LLMClient
from kitt.adapters.providers.constrained import select_action_route
from kitt.composition.turn import build_turn_processor
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_context import TurnContextMixin
from kitt.domain.entities import ContextPlan, ModelProfile, SemanticTask
from kitt.domain.local_model import auxiliaries_allowed, has_dedicated_context_profile
from kitt.domain.providers import LLMRequest, ProviderProtocolError, ShellResponse
from kitt.domain.shell_facade import SPEC, shell_contract, shell_envelope_schema
from kitt.router.router import TaskRouter
from kitt.security.context import ExecutionSecurityContext
from tests.test_constrained_decoding import DEFS, _capture_openai, _sse
from tests.test_shell_wire import Client


def test_openai_compat_shell_schema_route_and_400_json_object_fallback(monkeypatch):
    schema = shell_envelope_schema()
    envelope = json.dumps({"type": "shell", "content": "ls -la"})
    captured = _capture_openai(monkeypatch, _sse(envelope))
    request = LLMRequest(
        model="minicpm5",
        base_url="http://192.168.100.51:8080/v1",
        messages=[{"role": "user", "content": "List files."}],
        tool_definitions=DEFS,
        structured_action=True,
        response_schema=schema,
        wire_format="shell",
    )
    responses = list(OpenAIChatAdapter().stream(request))
    assert responses == [ShellResponse(envelope)]
    assert captured["payload"]["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "kitt_shell", "schema": schema},
    }
    assert "grammar" not in captured["payload"]
    assert "tools" not in captured["payload"]

    payloads = []
    calls = 0

    class _StreamResp:
        headers: dict = {}

        def __init__(self, lines):
            self._lines = lines

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def readline(self, _limit=-1):
            return self._lines.pop(0) if self._lines else b""

    def flaky_json_schema(req, timeout=None):
        nonlocal calls
        calls += 1
        payloads.append(json.loads(req.data.decode("utf-8")))
        if calls == 1:
            raise urllib.error.HTTPError(req.full_url, 400, "json_schema unsupported", {}, None)
        return _StreamResp(_sse(envelope).splitlines(keepends=True))

    monkeypatch.setattr(openai_chat, "secure_urlopen", flaky_json_schema)
    fallback_responses = list(OpenAIChatAdapter().stream(request))
    assert fallback_responses == [ShellResponse(envelope)]
    assert len(payloads) == 2
    assert payloads[1]["response_format"] == {"type": "json_object"}
    assert "grammar" not in payloads[1]


def test_ollama_shell_schema_route_yields_shell_response_and_enforces_limit(monkeypatch):
    schema = shell_envelope_schema()
    envelope = json.dumps({"type": "shell", "content": "pwd"})
    captured = {}

    class _FakeResp:
        def __init__(self, lines):
            self._lines = lines

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def __iter__(self):
            return iter(self._lines)

    def fake_urlopen(req, timeout=None):
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        return _FakeResp([
            json.dumps({"message": {"content": envelope}, "done": True}).encode("utf-8"),
        ])

    monkeypatch.setattr(ollama_mod, "secure_urlopen", fake_urlopen)
    req = LLMRequest(
        model="qwen2.5:7b-instruct",
        messages=[{"role": "user", "content": "Where am I?"}],
        tool_definitions=DEFS,
        structured_action=True,
        response_schema=schema,
        wire_format="shell",
    )
    out = list(OllamaAdapter().stream(req))
    assert out == [ShellResponse(envelope)]
    assert captured["payload"]["format"] == schema
    assert "tools" not in captured["payload"]

    def oversize_urlopen(req, timeout=None):
        return _FakeResp([
            json.dumps({"message": {"content": "x" * (SPEC.max_input_bytes + 1)}, "done": True}).encode("utf-8"),
        ])

    monkeypatch.setattr(ollama_mod, "secure_urlopen", oversize_urlopen)
    with pytest.raises(ProviderProtocolError, match="byte limit"):
        list(OllamaAdapter().stream(req))

    no_schema_req = LLMRequest(
        model="qwen2.5:7b-instruct",
        messages=[],
        tool_definitions=DEFS,
        structured_action=True,
        wire_format="shell",
    )
    with pytest.raises(ProviderProtocolError, match="GBNF"):
        list(OllamaAdapter().stream(no_schema_req))


def test_router_defaults_and_persists_explicit_json_opt_out(tmp_path):
    assert ModelProfile(backend="openai", model="gpt-4o").wire_format == "shell"
    router_file = tmp_path / ".kitt-router.json"
    router_file.write_text(json.dumps({
        "profiles": {
            "context": {"backend": "remoto", "model": "qwen", "supports_json": True},
            "execute": {"backend": "remoto", "model": "minicpm5", "supports_json": True, "wire_format": "bogus"},
            "legacy": {"backend": "openai", "model": "gpt-4o", "supports_tools": True, "wire_format": "json"},
        },
        "routing": {"context-gather": "context", "code-generation": "execute"},
    }))
    router = TaskRouter(str(tmp_path))
    assert router.config.profiles["context"].wire_format == "shell"
    assert router.config.profiles["execute"].wire_format == "shell"
    assert router.config.profiles["legacy"].wire_format == "json"

    router.save_config(str(tmp_path))
    saved = json.loads(router_file.read_text())
    assert "wire_format" not in saved["profiles"]["context"]
    assert "wire_format" not in saved["profiles"]["execute"]
    assert saved["profiles"]["legacy"]["wire_format"] == "json"


def test_localish_endpoint_requires_profile_lan_opt_in_and_blocks_metadata():
    endpoint = "http://192.168.1.20:8080/v1"
    generic = LLMClient(ModelProfile(backend="remoto", model="minicpm5", base_url=endpoint))
    assert generic._localish_endpoint("remoto", endpoint) is False
    assert generic._localish_endpoint("remoto", "http://169.254.169.254/latest/meta-data") is False
    assert generic._localish_endpoint("remoto", "https://api.example.com/v1") is False
    assert generic._localish_endpoint("openai", endpoint) is False
    assert generic._localish_endpoint("anthropic", "http://127.0.0.1:8080/v1") is False

    local = LLMClient(ModelProfile(backend="local", model="minicpm5", base_url=endpoint, trust_local_network=True))
    assert local._localish_endpoint("local", endpoint) is True
    assert local._localish_endpoint("local", "http://192.168.1.21:8080/v1") is False
    assert local._localish_endpoint("local", "http://169.254.169.254/latest/meta-data") is False


def test_read_only_plan_and_ask_turns_never_expose_shell_contract(tmp_path):
    for mode in ("plan", "ask"):
        client = Client(["Done."], wire_format="shell")
        processor = build_turn_processor(
            root_dir=str(tmp_path),
            execution_client=client,
            config=RuntimeConfig(history_enabled=False, persistence_enabled=False, semantic_mode="local"),
        )
        try:
            for profile in processor.router.config.profiles.values():
                profile.wire_format = "shell"
                profile.backend = "rustingstrata"
                profile.supports_grammar = True
            list(processor.run_turn(TurnCommand("conv", "Inspect workspace.", mode=mode, turn_id=f"t-{mode}", no_history=True)))
            prefix = client.requests[0][1]["system_prompt"]
            assert shell_contract() not in prefix
        finally:
            processor.close()
            processor.registry.close()


def test_dedicated_context_profile_enables_aux_contract_filter_and_task_routing(tmp_path):
    ctx_profile = ModelProfile(
        backend="local", model="Qwen3.5-4B-Q4_K_M", base_url="http://localhost:8080/v1",
        context_window=4096, supports_json=True,
    )
    exe_profile = ModelProfile(
        backend="remoto", model="minicpm5", base_url="http://192.168.100.51:8080/v1",
        context_window=16384, supports_json=True,
    )
    assert has_dedicated_context_profile(ctx_profile, exe_profile) is True
    assert has_dedicated_context_profile(exe_profile, exe_profile) is False
    assert auxiliaries_allowed(exe_profile, SimpleNamespace(local_aux_llm="auto"), context_profile=ctx_profile) is True
    assert auxiliaries_allowed(exe_profile, SimpleNamespace(local_aux_llm="off"), context_profile=ctx_profile) is False

    recorded = []

    class _FakeFilter:
        def __init__(self, **_kw):
            self.llm_client = None

        def compact_filter(self, prompt, **kwargs):
            profile = kwargs.get("decision_profile")
            recorded.append(profile is None)
            assert profile is not None and profile.max_output_tokens == 96
            return SimpleNamespace(
                task=SemanticTask(original_prompt=prompt, intent="PLAN", goal=prompt),
                plan=ContextPlan(enabled_tools=["read_file"]),
                source="DECISION",
            )

        def filter_and_plan(self, prompt, **kwargs):
            recorded.append(kwargs.get("deterministic_only"))
            return SimpleNamespace(
                task=SemanticTask(original_prompt=prompt, intent="PLAN", goal=prompt),
                plan=ContextPlan(enabled_tools=["read_file"]),
                source="LLM",
            )

    ctx_host = SimpleNamespace(
        router=SimpleNamespace(resolve_profile_for_task=lambda t: ("context", ctx_profile) if t == "context-gather" else ("execute", exe_profile)),
        execution_client=None,
        context_client=None,
        config=RuntimeConfig(),
        registry=SimpleNamespace(policy=SimpleNamespace(autonomy=SimpleNamespace(level="supervised"))),
        root_path=tmp_path,
        execution_budgets={},
        session_state=SimpleNamespace(),
        working_set=SimpleNamespace(touch_paths=lambda *_a, **_kw: None),
        _addresses_kitt=lambda _p: False,
        _provider_session_key=lambda *_a, **_kw: "sess",
        _record_latency=lambda *_a, **_kw: None,
    )
    with patch("kitt.core.turn_context.SemanticFilter", _FakeFilter):
        for ptype in ("USER", "CONTRACT_PLANNER", "CONTRACT_VALIDATOR", "GOAL"):
            sec = ExecutionSecurityContext(
                workspace_id="ws", conversation_id="c1", turn_id="t1",
                origin="USER" if ptype == "USER" else "SCHEDULE",
                principal_type=ptype, principal_id="p1",
                capabilities=frozenset(), trace_id="trace_1",
            )
            TurnContextMixin._run_semantic_filter(
                ctx_host, TurnCommand(conversation_id="c1", prompt="Analyze repo", security_context=sec),
            )
    assert recorded == [False, True, True, True]

    (tmp_path / ".kitt-router.json").write_text(json.dumps({
        "profiles": {
            "context": {
                "backend": "local", "model": "Qwen3.5-4B-Q4_K_M",
                "base_url": "http://localhost:8080/v1", "context_window": 4096,
                "max_output_tokens": 2048, "supports_tools": True, "supports_json": True,
            },
            "execute": {
                "backend": "remoto", "model": "minicpm5",
                "base_url": "http://192.168.100.51:8080/v1", "context_window": 16384,
                "max_output_tokens": 4096, "supports_tools": True, "supports_json": True,
            },
        },
        "routing": {
            "context-gather": "context",
            "validate-diff": "context",
            "code-generation": "execute",
            "chat": "execute",
        },
    }))
    processor = build_turn_processor(
        root_dir=str(tmp_path),
        execution_client=Client(["Done."], wire_format="shell"),
        config=RuntimeConfig(history_enabled=False, persistence_enabled=False, semantic_mode="local"),
    )
    try:
        plan_name, plan_prof, _, _ = processor._resolve_execution_profile(
            TurnCommand("conv", "Inspect files.", mode="plan", turn_id="t-plan", no_history=True),
            SemanticTask(original_prompt="Inspect files.", intent="PLAN", goal="Inspect files."),
        )
        assert plan_name == "context" and plan_prof.model == "Qwen3.5-4B-Q4_K_M"

        planner_sec = ExecutionSecurityContext(
            workspace_id=processor.workspace_id, conversation_id="conv", turn_id="t-planner",
            origin="CONTRACT_PLAN", principal_type="CONTRACT_PLANNER", principal_id="planner",
            capabilities=frozenset(), trace_id="trace_planner",
        )
        planner_name, planner_prof, _, _ = processor._resolve_execution_profile(
            TurnCommand("conv", "Plan contract.", mode="plan", turn_id="t-planner", no_history=True, security_context=planner_sec),
            SemanticTask(original_prompt="Plan contract.", intent="PLAN", goal="Plan contract."),
        )
        assert planner_name == "execute" and planner_prof.model == "minicpm5"

        planner_none_name, _, _, _ = processor._resolve_execution_profile(
            TurnCommand("conv", "Plan contract.", mode="plan", turn_id="t-planner-none", no_history=True, security_context=planner_sec),
            None,
        )
        assert planner_none_name == "execute"

        validator_sec = ExecutionSecurityContext(
            workspace_id=processor.workspace_id, conversation_id="conv", turn_id="t-val",
            origin="CONTRACT_VALIDATE", principal_type="CONTRACT_VALIDATOR", principal_id="validator",
            capabilities=frozenset(), trace_id="trace_val",
        )
        val_name, val_prof, _, _ = processor._resolve_execution_profile(
            TurnCommand("conv", "Validate diff.", mode="plan", turn_id="t-val", no_history=True, security_context=validator_sec),
            SemanticTask(original_prompt="Validate diff.", intent="PLAN", goal="Validate diff."),
        )
        assert val_name == "context" and val_prof.model == "Qwen3.5-4B-Q4_K_M"

        val_none_name, _, _, _ = processor._resolve_execution_profile(
            TurnCommand("conv", "Validate diff.", mode="plan", turn_id="t-val-none", no_history=True, security_context=validator_sec),
            None,
        )
        assert val_none_name == "context"

        huge_prompt = "x " * 9000
        fallback_name, fallback_prof, _, _ = processor._resolve_execution_profile(
            TurnCommand("conv", huge_prompt, mode="plan", turn_id="t-big", no_history=True),
            SemanticTask(original_prompt=huge_prompt, intent="PLAN", goal="Inspect files."),
        )
        assert fallback_name == "execute" and fallback_prof.model == "minicpm5"
    finally:
        processor.close()
        processor.registry.close()


def test_semantic_filter_disables_thinking_and_openai_chat_forwards_to_local_llamacpp():
    from kitt.context_filter.semantic_filter import SemanticFilter

    calls = []

    class _FakeLLM:
        def chat(self, messages, *, system_prompt=None, response_format=None, response_schema=None, session_key=None, think=None):
            calls.append({"think": think, "response_format": response_format})
            return json.dumps({
                "intent": "REFACTOR",
                "goal": "Refactor authentication token refresh flow in kitt/auth.py",
                "secondary_intents": [],
                "actions": ["refactor authentication token refresh flow"],
                "symbols": [],
                "paths": ["kitt/auth.py"],
                "technologies": ["python"],
                "constraints": [],
                "validation_hints": [],
                "risk": "LOW",
                "confidence": 1.0,
            })

    sf = SemanticFilter(
        ModelProfile(backend="local", model="Qwen3.5-4B-Q4_K_M", supports_json=True),
        llm_client=_FakeLLM(),
        local_mode="off",
    )
    res = sf.filter_and_plan(
        "Refactor the authentication token refresh flow in kitt/auth.py and explain the edge cases.",
        deterministic_only=False,
    )
    assert res.source == "LLM"
    assert calls == [{"think": False, "response_format": "json"}]

    adapter = OpenAIChatAdapter()
    local_payload = {"model": "Qwen3.5-4B-Q4_K_M", "messages": []}
    with patch("kitt.adapters.providers.backends.local_server.probe_llamacpp", return_value=object()) as probed:
        adapter._prepare_payload(
            LLMRequest(model="Qwen3.5-4B-Q4_K_M", messages=[], base_url="http://localhost:8080/v1", think=False),
            local_payload,
        )
        assert probed.call_count == 1
    assert local_payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert local_payload["reasoning_effort"] == "none"

    lan_payload = {"model": "minicpm5", "messages": []}
    with patch("kitt.adapters.providers.backends.local_server.probe_llamacpp", return_value=object()) as probed:
        adapter._prepare_payload(
            LLMRequest(model="minicpm5", messages=[], base_url="http://192.168.1.20:8080/v1", think=False),
            lan_payload,
        )
        probed.assert_not_called()
        adapter._prepare_payload(
            LLMRequest(model="minicpm5", messages=[], base_url="http://192.168.1.20:8080/v1",
                       think=False, conversation_key="authorized-lan-profile"),
            lan_payload,
        )
        probed.assert_called_once()
    assert lan_payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert lan_payload["reasoning_effort"] == "none"

    for blocked_url in ("https://api.openai.com/v1", "http://169.254.169.254/v1"):
        cloud_payload = {"model": "gpt-4o", "messages": []}
        with patch("kitt.adapters.providers.backends.local_server.probe_llamacpp") as probed:
            adapter._prepare_payload(
                LLMRequest(model="gpt-4o", messages=[], base_url=blocked_url, think=False),
                cloud_payload,
            )
            assert probed.call_count == 0
        assert "chat_template_kwargs" not in cloud_payload
        assert "reasoning_effort" not in cloud_payload


def test_shell_wire_downgrades_to_json_when_automatic_strong_sandbox_unavailable(tmp_path):
    from kitt.core.autonomy_policy import AutonomyPolicy
    from kitt.security.capabilities import CAP_PROCESS_RUN, CAP_REPO_READ, CAP_REPO_WRITE

    for strong_available, allow_auto, expected_shell in (
        (False, True, False),
        (True, True, True),
        (False, False, True),
    ):
        client = Client(["Done."], wire_format="shell")
        processor = build_turn_processor(
            root_dir=str(tmp_path),
            execution_client=client,
            config=RuntimeConfig(history_enabled=False, persistence_enabled=False, semantic_mode="local"),
        )
        try:
            for profile in processor.router.config.profiles.values():
                profile.wire_format = "shell"
                profile.backend = "rustingstrata"
                profile.supports_grammar = True
            processor.registry.policy.autonomy = (
                AutonomyPolicy.preset("autonomous") if allow_auto else AutonomyPolicy.preset("supervised")
            )
            target = tmp_path / "out.txt"
            target.write_text("seed\n", encoding="utf-8")
            sec = ExecutionSecurityContext(
                workspace_id=processor.workspace_id, conversation_id="conv", turn_id="t-sandbox",
                origin="GOAL", principal_type="GOAL", principal_id="goal-1",
                capabilities=frozenset({CAP_REPO_READ, CAP_REPO_WRITE, CAP_PROCESS_RUN}),
                trace_id="trace_sandbox",
            )
            with patch.object(processor.registry.process_runner.sandbox, "is_strong_available", return_value=strong_available):
                list(processor.run_turn(
                    TurnCommand(
                        "conv",
                        "Create the file out.txt and execute tests.",
                        mode="auto",
                        turn_id="t-sandbox",
                        no_history=True,
                        explicit_files={"out.txt"},
                        security_context=sec,
                    )
                ))
            prefix = client.requests[0][1]["system_prompt"]
            assert (shell_contract() in prefix) is expected_shell
        finally:
            processor.close()
            processor.registry.close()


def test_shell_action_route_for_anthropic_and_gemini_stays_native():
    for backend in ("anthropic", "gemini"):
        profile = ModelProfile(backend=backend, model="fixture", supports_tools=True, supports_json=True)
        assert profile.wire_format == "shell"
        assert select_action_route(profile, DEFS).kind == "native"
