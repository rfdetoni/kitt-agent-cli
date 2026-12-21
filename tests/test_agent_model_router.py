"""Deterministic specialist model decisions, privacy, fallback and persistence."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from kitt.agents.model_router import (
    AgentLLMPolicy, AgentModelRouter, AgentModelStore, apply_child_model_route,
)
from kitt.domain.entities import ModelProfile, RouterConfig
from kitt.router.router import TaskRouter


def _models():
    return {
        "execute": ModelProfile(backend="ollama", model="coder", base_url="http://127.0.0.1:11434",
                                supports_tools=True, context_window=16384),
        "review-proxy": ModelProfile(backend="kitt-reverse-proxy", model="review",
                                     base_url="http://127.0.0.1:3001", supports_tools=True),
        "creative-proxy": ModelProfile(backend="kitt-reverse-proxy", model="creative",
                                       base_url="http://127.0.0.1:3000", supports_tools=True),
        "review-direct": ModelProfile(backend="openai", model="critical",
                                      base_url="https://api.openai.com/v1", supports_tools=True),
        "context": ModelProfile(backend="ollama", model="small",
                                 base_url="http://127.0.0.1:11434", supports_tools=False),
    }


def _task_router(profiles=None, routing=None):
    router = TaskRouter.__new__(TaskRouter)
    router.config = RouterConfig(profiles=profiles or _models(), routing=routing or {
        "context-gather": "context", "validate-diff": "context",
    })
    return router


def _route():
    return AgentModelRouter(_task_router())


def test_different_agents_can_select_distinct_providers():
    router = _route()
    code = router.resolve("IMPLEMENT", AgentLLMPolicy(), privacy_mode="hybrid_redacted")
    critic = router.resolve(
        "REVIEW",
        AgentLLMPolicy.parse({"mode": "fixed", "primary": "review-proxy"}),
        privacy_mode="hybrid_redacted",
    )
    assert code["primary"] == "execute"
    assert critic["primary"] == "review-proxy"
    assert critic["fallbacks"] == []
    assert critic["profile"]["backend"] == "kitt-reverse-proxy"


def test_preferred_fallback_is_explicit_and_ordered():
    policy = AgentLLMPolicy.parse({
        "mode": "preferred", "primary": "review-proxy",
        "fallbacks": ["review-direct", "execute"],
        "temperature": 0.15, "max_output_tokens": 2048, "reasoning": "high",
    })
    decision = _route().resolve("REVIEW", policy, privacy_mode="hybrid_redacted")
    assert decision["primary"] == "review-proxy"
    assert [f["name"] for f in decision["fallbacks"]] == ["review-direct", "execute"]
    assert decision["profile"]["temperature"] == 0.15
    assert decision["reasoning"] == "high"


def test_local_only_rejects_remote_primary_and_filters_automatic_fallbacks():
    router = _route()
    with pytest.raises(PermissionError):
        router.resolve("REVIEW", AgentLLMPolicy.parse({
            "mode": "fixed", "primary": "review-proxy",
        }), privacy_mode="offline")
    policy = AgentLLMPolicy.parse({"mode": "auto", "remote_egress": "deny"})
    selected = router.resolve("REVIEW", policy, privacy_mode="hybrid_redacted")
    assert selected["primary"] in {"execute", "context"}
    assert all(profile["profile"]["backend"] == "ollama" for profile in selected["fallbacks"])


@pytest.mark.parametrize("bad", [
    {"mode": "fixed"},
    {"mode": "fixed", "primary": "execute", "fallbacks": ["review-proxy"]},
    {"mode": "preferred", "primary": "missing", "fallbacks": []},
    {"temperature": float("nan")},
    {"remote_egress": "always"},
    {"max_output_tokens": "1024"},
    {"unknown_field": "anything"},
])
def test_rejects_invalid_model_policy(bad):
    if bad.get("primary") == "missing":
        with pytest.raises(ValueError):
            _route().resolve("REVIEW", AgentLLMPolicy.parse(bad), privacy_mode="hybrid_redacted")
    else:
        with pytest.raises(ValueError):
            AgentLLMPolicy.parse(bad)


def test_model_preferences_roundtrip_atomic(tmp_path):
    store = AgentModelStore(tmp_path)
    assert store.load() == {}
    policy = AgentLLMPolicy.parse({
        "mode": "preferred", "primary": "review-proxy", "fallbacks": ["execute"],
        "remote_egress": "inherit", "require_tools": True,
    })
    store.save("critic", policy)
    assert store.load()["critic"] == policy
    assert (tmp_path / ".kitt-agent-models.json").is_file()


def test_snapshot_never_contains_plaintext_credentials():
    profiles = _models()
    profiles["review-direct"] = replace(profiles["review-direct"],
                                        api_key="FORBIDDEN_SECRET",
                                        credential_ref="env:OPENAI_API_KEY")
    router = AgentModelRouter(_task_router(profiles))
    result = router.resolve("REVIEW", AgentLLMPolicy.parse({
        "mode": "fixed", "primary": "review-direct",
    }), privacy_mode="hybrid_redacted")
    assert result["profile"]["api_key"] == ""
    assert result["profile"]["credential_ref"] == "env:OPENAI_API_KEY"


def test_child_runtime_uses_immutable_model_snapshot_and_proxy_scope():
    choice = _route().resolve("REVIEW", AgentLLMPolicy.parse({
        "mode": "preferred", "primary": "review-proxy", "fallbacks": ["execute"],
        "reasoning": "high",
    }), privacy_mode="hybrid_redacted")
    processor = SimpleNamespace()
    runtime = SimpleNamespace(processor=processor,
                              config=SimpleNamespace(privacy_mode="hybrid_redacted",
                                                     provider_park_seconds=5))
    apply_child_model_route(runtime, {"lineage": {"model_route": choice}})
    name, profile = processor._specialist_execution
    assert name == "review-proxy"
    assert profile.model == "review"
    assert processor.reasoning_effort == 90
    wrapped = processor.provider_client_factory(profile)
    assert [p.model for p in wrapped.alternatives] == ["coder"]
    wrapped.close()


def test_child_snapshot_privacy_revalidated_on_worker():
    choice = _route().resolve("REVIEW", AgentLLMPolicy.parse({
        "mode": "fixed", "primary": "review-proxy",
    }), privacy_mode="hybrid_redacted")
    runtime = SimpleNamespace(processor=SimpleNamespace(),
                              config=SimpleNamespace(privacy_mode="local_only",
                                                     provider_park_seconds=5))
    with pytest.raises(PermissionError):
        apply_child_model_route(runtime, {"lineage": {"model_route": choice}})

def test_child_worker_revalidates_persisted_egress_and_credential_refs():
    decision = _route().resolve(
        "REVIEW", AgentLLMPolicy.parse({
            "mode": "fixed", "primary": "execute", "remote_egress": "deny",
            "require_tools": True,
        }), privacy_mode="hybrid_redacted",
    )
    assert decision["remote_egress"] == "deny"
    runtime = SimpleNamespace(
        processor=SimpleNamespace(),
        config=SimpleNamespace(privacy_mode="hybrid_redacted", provider_park_seconds=5),
    )
    unsafe = {**decision, "profile": {**decision["profile"], "base_url": "https://remote.example",
                                      "backend": "openai"}}
    with pytest.raises(PermissionError, match="Remote child route"):
        apply_child_model_route(runtime, {"lineage": {"model_route": unsafe}})
    unsafe = {**decision, "profile": {**decision["profile"],
                                      "credential_ref": "plain-text-secret"}}
    with pytest.raises(ValueError, match="invalid credential reference"):
        apply_child_model_route(runtime, {"lineage": {"model_route": unsafe}})


def _workspace_routes():
    profiles = {
        "primary-z": ModelProfile("ollama", "development", context_window=16384),
        "assist-a": ModelProfile("ollama", "compact-context", context_window=4096),
        "checks": ModelProfile("ollama", "compact-validation", context_window=4096),
        "decision": ModelProfile("ollama", "classification-only", context_window=4096),
    }
    return _task_router(profiles, {
        "code-generation": "primary-z", "code-edit": "primary-z", "chat": "primary-z",
        "context-gather": "assist-a", "summarize": "assist-a", "validate-diff": "checks",
    })


@pytest.mark.parametrize(("role", "primary", "fallbacks"), [
    ("DISCOVER", "assist-a", ["primary-z"]),
    ("VERIFY", "checks", ["assist-a", "primary-z"]),
    ("IMPLEMENT", "primary-z", []),
    ("REVIEW", "primary-z", []),
    ("ARCHITECT", "primary-z", []),
])
def test_automatic_admission_uses_task_routes_not_profile_names(role, primary, fallbacks):
    route = AgentModelRouter(_workspace_routes()).resolve(
        role, AgentLLMPolicy(), privacy_mode="hybrid_redacted",
    )
    assert route["primary"] == primary
    assert [entry["name"] for entry in route["fallbacks"]] == fallbacks


def test_development_failover_does_not_use_auxiliary_only_profiles():
    from kitt.composition.runtime import _fallback_profiles

    router = _workspace_routes()
    router.config.profiles["execute-backup"] = ModelProfile("ollama", "backup-coder")
    assert [p.model for p in _fallback_profiles(
        router, router.config.profiles["primary-z"]
    )] == ["backup-coder"]


def test_offline_admission_never_delegates_to_a_remote_helper():
    router = _workspace_routes()
    router.config.profiles["checks"] = ModelProfile(
        "kitt-inference", "lan-only", base_url="http://192.168.1.5:8080/v1",
    )
    route = AgentModelRouter(router).resolve("VERIFY", AgentLLMPolicy(), privacy_mode="offline")
    assert route["primary"] == "assist-a"
    assert [item["name"] for item in route["fallbacks"]] == ["primary-z"]


@pytest.mark.parametrize(("role", "tools", "selected_role", "primary"), [
    (None, ["read_file", "search"], "DISCOVER", "assist-a"),
    (None, ["kitt_runtime"], "IMPLEMENT", "primary-z"),
    ("IMPLEMENT", ["write_file"], "IMPLEMENT", "primary-z"),
    ("VERIFY", ["read_file", "search"], "VERIFY", "checks"),
])
def test_spawn_handler_snapshots_worker_model_without_expanding_scope(
    role, tools, selected_role, primary,
):
    from unittest.mock import Mock

    from kitt.tools.handlers import ToolContext
    from kitt.tools.handlers.services_core import ChildSpawnHandler

    spawn = Mock(return_value=SimpleNamespace(id="worker-1"))
    registry = SimpleNamespace(
        child_tools=SimpleNamespace(spawn=spawn),
        _processor=SimpleNamespace(router=_workspace_routes()),
        runtime_config=SimpleNamespace(privacy_mode="hybrid_redacted"),
        task_plans=None,
    )
    ctx = ToolContext(registry, "turn", "conversation", "workspace", "USER")
    result = ChildSpawnHandler().execute({
        "task": "Inspect input parsing", "agent_role": role, "enabled_tools": tools,
        "allowed_paths": ["src/parser.py"], "token_budget": 1024, "timeout_seconds": 15,
    }, ctx)
    assert result.success
    admitted = spawn.call_args.kwargs
    assert admitted["agent_role"] == selected_role
    assert admitted["model_profile"] == primary
    assert admitted["model_route"]["primary"] == primary
    assert admitted["allowed_paths"] == ["src/parser.py"]
    assert admitted["enabled_tools"] == tools
    assert admitted["token_budget"] == 1024
    assert admitted["timeout_seconds"] == 15


@pytest.mark.parametrize("role", ["DISCOVER", "VERIFY"])
def test_scoped_child_skips_auxiliary_classifier_even_when_forced_on(role, tmp_path):
    from unittest.mock import Mock

    from kitt.composition.runtime import KittRuntime
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.core.turn_command import TurnCommand

    with KittRuntime.build(str(tmp_path), RuntimeConfig(local_aux_llm="on")) as runtime:
        processor = runtime.processor
        processor.router = _workspace_routes()
        decision = AgentModelRouter(processor.router).resolve(
            role, AgentLLMPolicy(), privacy_mode="hybrid_redacted",
        )
        apply_child_model_route(runtime, {"lineage": {"role": role, "model_route": decision}})
        classifier = Mock()
        processor.context_client = classifier
        cmd = TurnCommand(
            "conversation", "Inspect the parser behavior for incomplete JSON chunks.",
            agent_role=role,
        )
        task, _, result, _, _, _ = processor._run_semantic_filter(cmd)
        assert task.original_prompt == cmd.prompt
        assert result.source == "DETERMINISTIC_BYPASS"
        classifier.chat.assert_not_called()
        _, profile, _, _ = processor._resolve_execution_profile(cmd, task)
        assert profile.model == decision["profile"]["model"]


def test_worker_honors_disabled_provider_failover():
    selected = AgentModelRouter(_workspace_routes()).resolve(
        "DISCOVER", AgentLLMPolicy(), privacy_mode="hybrid_redacted",
    )
    assert selected["fallbacks"]
    runtime = SimpleNamespace(processor=SimpleNamespace(), config=SimpleNamespace(
        privacy_mode="hybrid_redacted", provider_park_seconds=5, provider_failover_enabled=False,
    ))
    apply_child_model_route(runtime, {"lineage": {"model_route": selected}})
    _, profile = runtime.processor._specialist_execution
    assert runtime.processor.provider_client_factory(profile).alternatives == []
    assert runtime.processor.context_client.alternatives == []
