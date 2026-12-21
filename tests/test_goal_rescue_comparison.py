"""Deterministic second-opinion A/B through the durable scheduler and verifier."""
from __future__ import annotations

from contextlib import ExitStack
import json
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest
from kitt_protocol import ExecutionBudget

from kitt.core.autonomy_policy import AutonomyPolicy
from kitt.core.execution_budget import ExecutionBudgetLedger
from kitt.core.progress_tracker import CROSS_TURN_STALL_REASON
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_command import execution_profile_id
from kitt.core.turn_events import (
    MetricsRecorded, ModelSelected, ToolCompleted, ToolStarted, TurnBlocked, TurnCompleted,
)
from kitt.core.turn_tool_helpers import _cross_turn_stalled, _tool_stall_fingerprint
from kitt.domain.entities import ModelProfile
from kitt.goals import review_runtime
from kitt.goals.executor import GoalStepExecutor
from kitt.goals.scheduler import GoalScheduler
from kitt.goals.service import GoalService
from kitt.history.service import HistoryService
from kitt.security.egress import EgressPolicy
from kitt.tools.models import ToolResult
from kitt.tools.process_runner import ProcessResult


SOURCE = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
HYPOTHESIS = "Compare the failing assertion's expected and actual values"
TEST_SOURCE = """import unittest
from calc import add

class Regression(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)
"""


class CodingFixture:
    """Script the model at the turn boundary; only known fixture code runs."""

    def __init__(self, root, *, repair):
        self.root = root
        self.repair = repair
        self.source = root / "calc.py"
        self.source.write_text(SOURCE, encoding="utf-8")
        (root / "test_calc.py").write_text(TEST_SOURCE, encoding="utf-8")
        self.primary = ModelProfile(
            backend="local", protocol="openai-compatible", model="small-primary",
            base_url="http://127.0.0.1:8080/v1", supports_tools=True,
        )
        self.advisor = ModelProfile(
            backend="local", protocol="openai-compatible", model="small-advisor",
            base_url="http://127.0.0.1:8081/v1", supports_tools=True,
        )
        self.router = SimpleNamespace(
            config=SimpleNamespace(profiles={"execute": self.primary, "advisor": self.advisor}, routing={}),
            resolve_profile_for_task=lambda _route: ("execute", self.primary),
        )
        self.prompts = []
        self.budgets = {}
        self.validations = 0
        self.host_results = []

    def run_tests(self):
        return subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "-v", "test_calc"],
            cwd=self.root, capture_output=True, text=True, timeout=5, check=False,
        )

    def run_verification(self, argv, **_kwargs):
        # ContractCheckRunner chooses the test independently of the advisor.
        result = self.run_tests()
        self.host_results.append(result.returncode)
        return ProcessResult(list(argv), result.returncode, result.stdout, result.stderr, 0.0)

    def run_turn(self, command):
        if command.security_context.principal_type == "CONTRACT_VALIDATOR":
            self.validations += 1
            assert self.host_results == [0], "Independent validation may not precede passing host tests"
            yield TurnCompleted(response='{"verdict":"OK","evidence":["Host test passed"],"issues":[]}')
            return

        assert command.security_context.principal_type == "GOAL"
        self.prompts.append(command.prompt)
        ordinal = len(self.prompts)
        budget = self.budgets[command.turn_id] = ExecutionBudgetLedger(ExecutionBudget(
            max_model_calls=4, max_input_tokens=4096, max_output_tokens=1024,
            max_total_tokens=5120, max_cost=1, max_duration_ms=60_000,
            max_tool_calls=8, max_subagents=0,
        ))
        budget.reserve_model_call(input_tokens=12)
        budget.record_model_output(output_tokens=3)
        command.rescue_observed_profile_id = execution_profile_id(self.primary)
        yield ModelSelected(profile_name="execute", model=self.primary.model)
        yield MetricsRecorded(input_tokens=12, output_tokens=3)
        if ordinal > 2:
            assert HYPOTHESIS in command.prompt
            if self.repair:
                self.source.write_text(FIXED, encoding="utf-8")
            yield TurnCompleted(response="Fixed the arithmetic.")
            return

        tool = "kitt_runtime"
        args = {"operation": "process.run", "arguments": {"argv": ["pytest", "-q"]}}
        for index in range(2 if ordinal == 1 else 1):
            test = self.run_tests()
            assert test.returncode == 1
            call_id = f"{command.turn_id}:{index}"
            yield ToolStarted(tool_name=tool, args=args, call_id=call_id)
            result = ToolResult(
                False,
                json.dumps({
                    "stdout": test.stdout,
                    "stderr": re.sub(r" in [\d.]+s\n", " in 0.000s\n", test.stderr),
                    "returncode": test.returncode,
                    "timed_out": False,
                    "cancelled": False,
                    "sandbox": "fixture",
                }),
                error="Sandbox command failed; examine returncode and stderr",
                metadata={"operation": "process.run"},
            )
            fingerprint = _tool_stall_fingerprint(
                tool, args, success=False, output=result.output, error=result.error,
            )
            stalled = _cross_turn_stalled(command, tool, args, "same-command", result, fingerprint)
            yield ToolCompleted(
                tool_name=tool, call_id=call_id, success=False, output=result.output,
                error=result.error, metadata=result.metadata,
            )
            if stalled:
                yield TurnBlocked(reason=CROSS_TURN_STALL_REASON)
                return
        yield TurnBlocked(reason="Execution budget checkpoint: fixture")


@pytest.fixture
def comparison(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    monkeypatch.delenv("KITT_GOAL_RESCUE_PROFILE", raising=False)
    monkeypatch.setattr(GoalScheduler, "_continuation_delay", staticmethod(lambda _: 0.0))
    with ExitStack() as resources:
        history = HistoryService(str(tmp_path))
        resources.callback(history.close)
        conversation = history.new_conversation()
        goals = GoalService(history.db)
        goal = goals.create_contract(
            conversation["id"],
            "Fix calc.py and pass the regression test.",
            [{
                "local_id": "FINAL",
                "kind": "final",
                "title": "Repair arithmetic",
                "prompt": "Fix calc.py and run its regression test.",
                "validation_prompt": "Check that the original regression test passes.",
                "success_criteria": ["python.targeted-tests"],
                "check_ids": ["python.targeted-tests"],
                "paths": ["calc.py"],
            }],
            capabilities=["process.run", "repo.read", "repo.write"],
            max_attempts=5,
        )

        def run_arm(fixture):
            runtime = SimpleNamespace(
                canonical_root=tmp_path,
                config=RuntimeConfig(provider_failover_enabled=False),
                database=history.db,
                workspace_id=history.workspace_id,
                goals=goals,
                router=fixture.router,
                processor=SimpleNamespace(
                    run_turn=fixture.run_turn, router=fixture.router,
                    execution_budgets=fixture.budgets,
                ),
                egress_policy=EgressPolicy(mode="local_only"),
                registry=SimpleNamespace(process_runner=SimpleNamespace(run=fixture.run_verification)),
                policy=SimpleNamespace(
                    autonomy=AutonomyPolicy.preset("autonomous"), evaluate_tool=lambda *_a, **_kw: "ALLOW",
                ),
            )

            def scheduler():
                scheduler = GoalScheduler(history.db, goals, runtime_step_executor=GoalStepExecutor(lambda: runtime))
                resources.callback(scheduler.stop)
                return scheduler

            first = scheduler()
            assert first.schedule_goal(goal.id, heartbeat_enabled=True)
            assert first.check_and_execute_due()[0]["status"] == "INCOMPLETE"
            first.stop()
            restarted = scheduler()
            return restarted, scheduler, goals, goal

        yield run_arm


def test_single_model_stays_blocked_after_durable_no_progress(tmp_path, comparison):
    fixture = CodingFixture(tmp_path, repair=True)
    scheduler, _, goals, goal = comparison(fixture)
    stop = scheduler.check_and_execute_due()[0]
    assert stop["status"] == "BLOCKED"
    assert stop["result"]["block_reason"] == "NO_PROGRESS"
    assert scheduler.check_and_execute_due() == []
    assert goals.get(goal.id).turns_used == 2
    assert len(fixture.prompts) == 2
    assert fixture.source.read_text(encoding="utf-8") == SOURCE
    assert fixture.host_results == []


@pytest.fixture
def advisor(monkeypatch):
    calls = []
    response = ['{"hypothesis":"compare_expected_actual"}']

    class ScriptedAdvisor:
        def __init__(self, profile, *, retry_policy, endpoint_policy, close_provider_sessions):
            assert retry_policy.config.max_retries == 0
            assert close_provider_sessions is False
            assert endpoint_policy is not None
            assert not profile.supports_tools and profile.max_output_tokens <= 96
            self.profile = profile

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def chat(self, messages, **kwargs):
            calls.append((self.profile, messages, kwargs))
            kwargs["usage_callback"]({"prompt_tokens": 5, "completion_tokens": 4})
            return response[0]

    monkeypatch.setattr(review_runtime, "LLMClient", ScriptedAdvisor)
    return calls, response


@pytest.mark.parametrize("repair", [True, False])
def test_two_small_models_cannot_skip_the_independent_host_check(
    tmp_path, monkeypatch, comparison, advisor, repair,
):
    monkeypatch.setenv("KITT_GOAL_RESCUE_PROFILE", "advisor")
    calls, _ = advisor
    fixture = CodingFixture(tmp_path, repair=repair)
    scheduler, restart_scheduler, goals, goal = comparison(fixture)
    assert calls == []

    proposed = scheduler.check_and_execute_due()[0]
    assert proposed["status"] == "INCOMPLETE", proposed
    assert proposed["result"]["rescue"] == {"status": "retry_scheduled", "requested": True}
    assert len(calls) == 1
    assert calls[0][0].model == fixture.advisor.model
    advice_input = calls[0][1][0]["content"]
    assert str(tmp_path) not in advice_input
    assert "AssertionError: -1 != 5" not in advice_input
    assert len(fixture.prompts) == 2
    assert fixture.source.read_text(encoding="utf-8") == SOURCE
    assert goals.get(goal.id).state == "ACTIVE"
    assert goals.get(goal.id).tokens_used >= 39
    assert sorted(budget.model_calls for budget in fixture.budgets.values()) == [1, 2]

    scheduler.stop()
    scheduler = restart_scheduler()
    continued = scheduler.check_and_execute_due()[0]
    assert len(calls) == 1
    assert len(fixture.prompts) == 3
    assert fixture.host_results == ([0] if repair else [1]), continued
    assert (tmp_path / "test_calc.py").read_text(encoding="utf-8") == TEST_SOURCE
    if repair:
        assert continued["status"] == "ITEM_DONE"
        assert fixture.validations == 1
        assert goals.get(goal.id).state == "SUCCEEDED"
        assert scheduler.check_and_execute_due() == []
    else:
        assert continued["status"] == "BLOCKED"
        assert fixture.validations == 0
        assert not goals.contract_complete(goal.id)
        assert scheduler.check_and_execute_due() == []


def test_invalid_advice_does_not_requeue_the_stalled_item(tmp_path, monkeypatch, comparison, advisor):
    monkeypatch.setenv("KITT_GOAL_RESCUE_PROFILE", "advisor")
    calls, response = advisor
    response[0] = '{"hypothesis":"unknown_option"}'
    fixture = CodingFixture(tmp_path, repair=True)
    scheduler, _, goals, goal = comparison(fixture)

    stop = scheduler.check_and_execute_due()[0]
    assert stop["status"] == "BLOCKED", stop
    assert stop["result"]["block_reason"] == "NO_PROGRESS"
    assert len(calls) == 1
    assert scheduler.check_and_execute_due() == []
    assert goals.get(goal.id).turns_used == 2
    assert fixture.source.read_text(encoding="utf-8") == SOURCE
