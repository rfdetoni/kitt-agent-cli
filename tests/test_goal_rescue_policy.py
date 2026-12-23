from __future__ import annotations

import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from kitt.core.execution_budget import ExecutionBudgetLedger
from kitt.core.turn_events import ToolCompleted
from kitt.core.turn_command import execution_profile_id
from kitt.domain.entities import ModelProfile
from kitt.goals.models import ContractItem, Goal
from kitt.domain.rescue_protocol import classify_rescue_failure
from kitt.goals.rescue import GoalRescue, RESCUE_PROFILE_ENV
from kitt.security.egress import EgressPolicy
from kitt_protocol import ExecutionBudget


class State:
    def __init__(self):
        self.rows = {}

    def get(self, key):
        return self.rows.get(key)

    def set(self, key, value, *, ttl_seconds, expected_value):
        if self.rows.get(key) != expected_value:
            return False
        self.rows[key] = value
        return True


@pytest.fixture
def rescue(tmp_path, monkeypatch):
    monkeypatch.setenv(RESCUE_PROFILE_ENV, "advisor")
    now = time.time()
    goal = Goal(
        "goal", "conv", "private full objective", "RUNNING", 20_000, 8, 300,
        0, 0, 0, started_at=now, lease_id="lease", lease_expires_at=now + 60,
        lease_owner_id="worker",
    )
    item = ContractItem(
        "item", "goal", 0, "T01", "task", "private /home/example/.ssh/id_title",
        "private full prompt", "private validation prompt",
    )
    wallet = ExecutionBudgetLedger(ExecutionBudget(
        max_model_calls=4, max_total_tokens=4000, max_input_tokens=3000,
        max_output_tokens=1000, max_cost=1, max_duration_ms=30000,
        max_tool_calls=6, max_subagents=1,
    ))
    profiles = {
        "primary": ModelProfile("ollama", "primary-model"),
        "advisor": ModelProfile("openai", "secondary-model", base_url="https://api.openai.com/v1"),
    }
    active = SimpleNamespace(current=goal)
    runtime = SimpleNamespace(
        workspace_id="ws", canonical_root=tmp_path, goals=SimpleNamespace(get=lambda _id: active.current),
        egress_policy=EgressPolicy(),
        processor=SimpleNamespace(
            router=SimpleNamespace(config=SimpleNamespace(profiles=profiles)),
            execution_budgets={"turn": wallet},
        ),
    )
    state = State()
    security = SimpleNamespace(fencing_token="lease", fencing_owner_id="worker")
    return GoalRescue(runtime, goal, item, state), profiles, security, wallet


def test_known_host_failure_and_ambiguous_shell_do_not_become_rescue_hypotheses():
    def outcome(argv, output, **metadata):
        return classify_rescue_failure(
            ("kitt_runtime", {"operation": "process.run", "arguments": {"argv": argv}}),
            ToolCompleted(success=False, output=output, metadata=metadata),
        )

    assert outcome(["pytest", "-q"], "AssertionError: expected values differ") == "test_assertion"
    assert outcome(["mvn", "compile"], json.dumps({
        "stderr": "[ERROR] java.nio.file.AccessDeniedException: /home/test/.m2",
    })) == "host_blocked"
    assert outcome(["mvn", "compile"], "[ERROR] cannot find symbol") == "unresolved_symbol"
    assert outcome(["mvn", "compile"], "[ERROR] cannot find symbol", retry_same_command=False) == "host_blocked"
    assert outcome(["sh", "-c", "pytest -q | tail -20"], "AssertionError: unrelated output") is None
    assert outcome(["mvn", "compile"], "Build error in unsupported format") is None


@pytest.mark.parametrize("case,diagnostic,expected", [
    ("disabled", "test_assertion", "disabled"),
    ("host", "host_blocked", "host_blocked"),
    ("same", "test_assertion", "no_distinct_profile"),
    ("proxy", "test_assertion", "indirect_provider"),
    ("untrusted", "test_assertion", "endpoint_not_trusted"),
    ("offline", "test_assertion", "privacy_blocked"),
    ("budget", "test_assertion", "budget_unavailable"),
])
def test_ineligible_rescue_never_contacts_a_model(rescue, monkeypatch, case, diagnostic, expected):
    helper, profiles, security, wallet = rescue
    if case == "disabled":
        monkeypatch.delenv(RESCUE_PROFILE_ENV)
    elif case == "same":
        profiles["advisor"] = replace(profiles["advisor"], model="primary-model:latest")
    elif case == "proxy":
        profiles["advisor"] = replace(profiles["advisor"], protocol="kitt-reverse-proxy")
    elif case == "untrusted":
        profiles["advisor"] = replace(profiles["advisor"], base_url="https://untrusted.invalid/v1")
    elif case == "offline":
        helper.runtime.egress_policy = EgressPolicy(mode="offline")
    elif case == "budget":
        for _ in range(4):
            wallet.reserve_model_call()

    def unexpected(*args, **kwargs):
        pytest.fail("Advisor transport must not be contacted")

    monkeypatch.setattr("kitt.goals.review_runtime.LLMClient", unexpected)
    usage = {"tokens": 0, "cost": 0.0, "redactions": 0, "requested": False}
    assert helper.consult(diagnostic, "primary", "turn", security, usage,
                          observed_profile_id=execution_profile_id(profiles["primary"])) == expected
    assert not usage["requested"]
    assert helper.claim_retry(security) is None


@pytest.mark.parametrize("reply,expected", [
    ('{"hypothesis":"compare_expected_actual"}', "retry_scheduled"),
    ('{"hypothesis":"compare_expected_actual","command":"run unchecked"}', "no_new_hypothesis"),
    ('{"hypothesis":null,"hypothesis":"compare_expected_actual"}', "not_available_or_invalid"),
    (TimeoutError("private timeout"), "not_available_or_invalid"),
])
def test_one_egress_safe_advisor_request_and_a_durable_single_retry(rescue, monkeypatch, reply, expected):
    helper, profiles, security, budget = rescue
    calls = []
    state = helper.state

    class Transport:
        def __init__(self, profile, *, retry_policy, endpoint_policy, close_provider_sessions):
            assert profile.model == profiles["advisor"].model
            assert profile.max_output_tokens <= 96
            assert not profile.supports_tools
            assert retry_policy.config.max_retries == 0
            assert not close_provider_sessions
            assert endpoint_policy.is_trusted(profile.backend, profile.base_url)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def chat(self, messages, **kwargs):
            assert state.get(helper.key)["phase"] == "attempted"
            assert "private" not in str(messages) and "/home/" not in str(messages)
            assert set(kwargs) == {
                "system_prompt", "session_key", "usage_callback", "attempt_callback",
                "think", "transport_cancellation",
            }
            assert not kwargs["transport_cancellation"].allow_connection_replay
            kwargs["attempt_callback"](0)
            calls.append(messages)
            if isinstance(reply, Exception):
                raise reply
            kwargs["usage_callback"]({"prompt_tokens": 55, "completion_tokens": 8})
            return reply

    monkeypatch.setattr("kitt.goals.review_runtime.LLMClient", Transport)
    usage = {"tokens": 0, "cost": 0.0, "redactions": 0, "requested": False}
    observed = execution_profile_id(profiles["primary"])
    assert helper.consult("test_assertion", "primary", "turn", security, usage, observed_profile_id=observed) == expected
    same = GoalRescue(helper.runtime, helper.goal, helper.item, state)
    assert same.consult("test_assertion", "primary", "turn", security, usage, observed_profile_id=observed) == "already_attempted"
    assert len(calls) == 1
    assert usage["requested"] and usage["tokens"] > 0
    assert budget.snapshot()["stages"]["goal-rescue"]["model_calls"] == 1
    if expected == "retry_scheduled":
        monkeypatch.delenv(RESCUE_PROFILE_ENV)
        assert same.claim_retry(security) is None
        monkeypatch.setenv(RESCUE_PROFILE_ENV, "advisor")
        original = profiles["primary"]
        profiles["primary"] = replace(original, base_url="http://localhost:12345")
        assert same.claim_retry(security) is None
        profiles["primary"] = original
        suggestion, pin, proof = same.claim_retry(security)
        assert proof.diagnostic == "test_assertion" and not proof.gate
        assert "expected and actual values" in suggestion
        assert pin == ("primary", observed)
    assert same.claim_retry(security) is None



def test_primary_retry_uses_only_the_pinned_transport_through_run_turn(tmp_path, monkeypatch):
    from kitt.composition.turn import build_turn_processor
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_events import ModelSelected, TurnBlocked, TurnCompleted
    from kitt.security.context import ExecutionSecurityContext
    from tests.test_shell_wire import Client

    primary = ModelProfile("ollama", "original", supports_json=True, wire_format="json")
    other = replace(primary, model="must-not-be-used")
    processor = build_turn_processor(
        root_dir=str(tmp_path),
        config=RuntimeConfig(history_enabled=False, persistence_enabled=False, semantic_mode="local"),
    )
    calls = []
    processor.router.config.profiles.update(primary=primary, other=other)
    processor.router.config.routing["code-generation"] = "other"

    def create(profile, *, retry_policy):
        assert retry_policy.config.max_retries == 0
        calls.append(profile.model)
        return Client(["Ready."], wire_format="json")

    def forbidden(*_args, **_kwargs):
        pytest.fail("Provider fallback was used")

    monkeypatch.setattr(processor, "model_client_factory", create)
    monkeypatch.setattr(processor, "provider_client_factory", forbidden, raising=False)
    security = ExecutionSecurityContext(
        workspace_id=processor.workspace_id, conversation_id="conv", turn_id="",
        principal_type="GOAL", principal_id="test-goal", origin="SCHEDULE",
        capabilities=frozenset(), trace_id="goal:test", fencing_token="lease",
        fencing_owner_id="worker",
    )
    try:
        pin = ("primary", execution_profile_id(primary))
        cmd = TurnCommand("conv", "Reply ready.", no_history=True, security_context=security, rescue_retry_profile=pin)
        events = list(processor.run_turn(cmd))
        assert calls == ["original"]
        assert any(isinstance(event, ModelSelected) and event.profile_name == "primary" for event in events)
        assert any(isinstance(event, TurnCompleted) for event in events)

        processor.router.config.profiles["primary"] = replace(primary, base_url="http://localhost:12345")
        cmd = TurnCommand("conv", "Reply ready.", no_history=True, security_context=security, rescue_retry_profile=pin)
        events = list(processor.run_turn(cmd))
        assert calls == ["original"]
        assert any(isinstance(event, TurnBlocked) for event in events)
    finally:
        processor.close()
        processor.registry.close()


def test_rescue_replay_guard_stops_committed_effect_before_dispatch(tmp_path, monkeypatch):
    from kitt.composition.turn import build_turn_processor
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_events import ToolStarted, TurnBlocked
    from kitt.core.turn_tool_helpers import rescue_effect_signature
    from kitt.security.context import ExecutionSecurityContext
    from tests.test_shell_wire import Client

    processor = build_turn_processor(
        root_dir=str(tmp_path),
        config=RuntimeConfig(history_enabled=False, persistence_enabled=False, semantic_mode="local"),
    )
    primary = ModelProfile("ollama", "original", supports_json=True, wire_format="json")
    processor.router.config.profiles["primary"] = primary
    args = {"operation": "repo.write_file", "arguments": {"path": "already.txt", "content": "new write"}}
    payload = json.dumps({"name": "kitt_runtime", "arguments": args})
    monkeypatch.setattr(processor, "model_client_factory", lambda *_args, **_kw: Client(
        [f"<kitt-tool>{payload}</kitt-tool>"], wire_format="json",
    ))
    call = rescue_effect_signature("kitt_runtime", args)
    assert call is not None
    assert rescue_effect_signature("run_command", {"argv": ["pytest", "-q"]}) is None
    assert rescue_effect_signature("run_command", {"argv": ["sh", "-c", "pytest -q && touch receipt"]}) is not None
    security = ExecutionSecurityContext(
        workspace_id=processor.workspace_id, conversation_id="conv", turn_id="",
        principal_type="GOAL", principal_id="test-goal", origin="SCHEDULE",
        capabilities=frozenset({"repo.write"}), trace_id="goal:test",
        fencing_token="lease", fencing_owner_id="worker",
    )
    plan = TurnCommand(
        "conv", "Implement the pending work.", no_history=True, security_context=security,
        rescue_retry_profile=("primary", execution_profile_id(primary)),
        rescue_completed_effects=frozenset({call}),
    )
    try:
        events = list(processor.run_turn(plan))
        assert any(isinstance(event, TurnBlocked) and "repeated completed mutation" in event.reason for event in events), events
        assert not any(isinstance(event, ToolStarted) for event in events)
        assert not (tmp_path / "already.txt").exists()
    finally:
        processor.close()
        processor.registry.close()


def test_failed_selective_branch_never_dispatches_diagnostic_fallback(rescue, monkeypatch):
    from kitt.goals import rescue_trials

    helper, profiles, security, _ = rescue
    profiles["advisor"] = ModelProfile("local", "secondary", "http://127.0.0.1:8081/v1", context_window=8192)
    monkeypatch.setattr("kitt.goals.rescue._registered_gate", lambda *_: {"gate": "fixed-gate"})
    attempts = []
    def selective(*_args, **_kwargs):
        attempts.append("selective")
        return rescue_trials.TrialOutcome("parallel_not_verified", model_attempts=2, gate_attempts=3, wall_ms=100)
    monkeypatch.setattr(rescue_trials, "run_rescue_trials", selective)

    def unexpected(*_args, **_kwargs):
        pytest.fail("No advisory fallback is permitted after candidate attempts")
    monkeypatch.setattr("kitt.goals.rescue.ReviewModelCall", unexpected)
    usage = {"tokens": 0, "cost": 0.0, "redactions": 0, "requested": False}
    assert helper.consult("test_assertion", "primary", "turn", security, usage,
                          observed_profile_id=execution_profile_id(profiles["primary"])) == "parallel_not_verified"
    assert attempts == ["selective"]
    assert helper.trial_metrics == {"model_attempts": 2, "gate_attempts": 3, "wall_ms": 100}
    assert helper.claim_retry(security) is None
    assert helper.consult("test_assertion", "primary", "turn", security, usage,
                          observed_profile_id=execution_profile_id(profiles["primary"])) == "already_attempted"
