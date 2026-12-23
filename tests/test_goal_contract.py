from __future__ import annotations
from kitt.composition.turn import build_turn_processor

import json
import sqlite3
import tempfile
import unittest
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from kitt.core.turn_command import TurnCommand
from kitt.core.turn_events import ToolStarted, TurnCancelled, TurnCompleted, TurnFailed
from kitt.core.cancellation import CancellationRegistry
from kitt.core.turn_processor import TurnProcessor
from kitt.core.runtime_config import RuntimeConfig
from kitt.domain.entities import ModelProfile
from kitt.core.turn_tool_loop import (
    _goal_contract_uses_outer_verification,
    _goal_needs_first_host_action,
    _task_plan_context,
)
from kitt.goals.contract import ContractPlanner
from kitt.goals.contract_execution import ContractStep, build_contract_prompt
from kitt.goals.evidence_journal import GoalEvidenceJournal
from kitt.runtime.state import RuntimeStateStore
from kitt.goals.contract_store import ContractLeaseError
from kitt.goals.auto_contract import (
    automatic_contract_capabilities,
    cancel_automatic_contract,
    goal_inputs_key,
    iter_automatic_contract,
)
from kitt.goals.contract_validation import ContractValidator, parse_validation_report
from kitt_protocol import decode_json_object
from kitt.goals.progress import publish_goal_progress
from kitt.goals.executor import GoalStepExecutor
from kitt.goals.scheduler import GoalScheduler
from kitt.goals.service import GoalService
from kitt.history.database import HistoryDatabase
from kitt.history.migrations import CURRENT_SCHEMA_VERSION, MigrationRunner
from kitt.security.capabilities import CAP_MCP_CALL, CAP_NETWORK_ACCESS
from kitt.adapters.providers.agent_contract import parse_structured_result
from kitt.goals.completion import AutonomousCompletionEngine
from kitt.goals.review import AdversarialCodeReviewer


def _done_result(paths=None):
    return {
        "status": "ITEM_DONE",
        "tokens": 0,
        "cost": 0.0,
        "contract_evidence": {
            "changed_paths": list(paths or []),
            "host_checks": {},
            "validation": {
                "verdict": "OK",
                "evidence": ["independent validation passed"],
                "issues": [],
            },
            "verification": {
                "success": True,
                "score": 1.0,
                "checks": [],
            },
        },
    }


def _item(
    local_id: str,
    *,
    kind: str = "task",
    depends_on=None,
    criteria=None,
    check_ids=None,
    paths=None,
):
    return {
        "local_id": local_id,
        "kind": kind,
        "title": f"Title {local_id}",
        "prompt": f"Implement {local_id}",
        "validation_prompt": f"Validate {local_id}",
        "success_criteria": list(criteria or [f"{local_id} works"]),
        "check_ids": list(check_ids or []),
        "paths": list(paths or []),
        "depends_on": list(depends_on or []),
    }



def _as_json_result(payload):
    return json.dumps(payload)

class GoalContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = HistoryDatabase(":memory:")
        now = 1.0
        with self.db.get_connection() as connection:
            connection.execute(
                """INSERT INTO workspaces(
                    id,canonical_path_hash,display_name,created_at,last_opened_at
                ) VALUES(?,?,?,?,?)""",
                ("ws", "hash", "workspace", now, now),
            )
            connection.execute(
                """INSERT INTO conversations(
                    id,workspace_id,title,status,created_at,updated_at
                ) VALUES(?,?,?,?,?,?)""",
                ("conv", "ws", "contract tests", "ACTIVE", now, now),
            )
        self.goals = GoalService(self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _contract(self, *, max_attempts=3):
        return self.goals.create_contract(
            "conv",
            "Complete the request",
            [
                _item("T01", paths=["kitt/a.py"]),
                _item(
                    "FINAL",
                    kind="final",
                    depends_on=["T01"],
                    paths=["kitt/a.py"],
                ),
            ],
            ["repo.read", "repo.search", "artifact.read"],
            None,
            1800,
            max_attempts,
        )

    def test_planner_rejects_model_authority_and_path_traversal(self):
        planner = ContractPlanner(
            SimpleNamespace(canonical_root=Path(self.tmp.name))
        )
        valid = {
            "items": [
                _item("T01", paths=["src/a.py"], check_ids=["python.tests"]),
                _item("FINAL", kind="final", depends_on=["T01"]),
            ]
        }
        items = planner.validate(valid)
        self.assertEqual(items[-1]["depends_on"], ["T01"])
        # The planner's explicit FINAL is not silently expanded with all
        # upstream criteria, checks, paths and dependencies.
        self.assertEqual(items[-1]["check_ids"], [])
        self.assertEqual(items[-1]["paths"], [])
        self.assertEqual(items[-1]["success_criteria"], ["FINAL works"])

        for forbidden in ("capabilities", "gates", "argv"):
            payload = json.loads(json.dumps(valid))
            payload["items"][0][forbidden] = ["process.run"]
            with self.assertRaises(ValueError):
                planner.validate(payload)

        traversal = json.loads(json.dumps(valid))
        traversal["items"][0]["paths"] = ["../escape.py"]
        with self.assertRaises((ValueError, PermissionError)):
            planner.validate(traversal)

        unknown_check = json.loads(json.dumps(valid))
        unknown_check["items"][0]["check_ids"] = ["model.invented.check"]
        with self.assertRaises(ValueError):
            planner.validate(unknown_check)

        path_overflow = {
            "items": [
                _item("T01", paths=[f"a/{idx}.py" for idx in range(40)]),
                _item(
                    "T02",
                    paths=[f"b/{idx}.py" for idx in range(40)],
                    depends_on=["T01"],
                ),
                _item("FINAL", kind="final", depends_on=["T02"]),
            ]
        }
        with self.assertRaises(ValueError):
            planner.validate(path_overflow)

    def test_planner_revises_protected_git_scope_without_bypassing_policy(self):
        planner = ContractPlanner(SimpleNamespace(canonical_root=Path(self.tmp.name)))
        original = {
            "items": [
                _item("T01", paths=["mbs-wine/.git"]),
                _item("FINAL", kind="final", depends_on=["T01"]),
            ]
        }
        with self.assertRaisesRegex(ValueError, r"Protected workspace path component: \.git"):
            planner.validate(original)
        with self.assertRaises(PermissionError):
            planner.fs.relative("mbs-wine/.git/config")

        corrected = {
            "items": [
                _item("T01", paths=["mbs-wine/README.md"]),
                _item("FINAL", kind="final", depends_on=["T01"]),
            ]
        }
        with patch.object(planner, "_run_plan_turn", side_effect=[
            json.dumps(original), json.dumps(corrected),
        ]) as run:
            accepted = planner.plan("conv", "Prepare mbs-wine and commit the changes")
        self.assertEqual(run.call_count, 2)
        self.assertEqual(accepted[0]["paths"], ["mbs-wine/README.md"])
        self.assertIn("Protected workspace path component", run.call_args_list[1].args[1])

    def test_final_preserves_authored_scope_when_optional_tasks_exist(self):
        planner = ContractPlanner(
            SimpleNamespace(canonical_root=Path(self.tmp.name))
        )
        steps = [
            _item("T00", criteria=["preflight verified"], paths=["reports/environment.md"]),
            _item("T01", criteria=["MVP works"], depends_on=["T00"],
                  paths=["src/catalog.py"], check_ids=["python.tests"]),
            _item("T06", criteria=["optional integration recorded"],
                  depends_on=["T01"], paths=["src/optional.py"]),
            _item("FINAL", kind="final", criteria=["MVP report is auditable"],
                  depends_on=["T01"], paths=["reports/final.md"]),
        ]
        accepted = planner.validate({"items": steps})
        self.assertEqual(accepted[-1]["depends_on"], ["T01"])
        self.assertEqual(accepted[-1]["success_criteria"], ["MVP report is auditable"])
        self.assertEqual(accepted[-1]["check_ids"], [])
        self.assertEqual(accepted[-1]["paths"], ["reports/final.md"])
        self.assertEqual(steps[-1], accepted[-1])

    def test_local_acceptance_preserves_authored_final_criteria(self):
        planner = ContractPlanner(SimpleNamespace(
            canonical_root=Path(self.tmp.name),
            workspace_id="ws", processor=SimpleNamespace(),
        ))
        proposal = {
            "items": [
                _item("T01", paths=["security/policy.py"]),
                _item("T02", depends_on=["T01"], paths=["security/optional.py"]),
                _item("FINAL", kind="final", depends_on=["T01"],
                      criteria=["Document verified result"], paths=["reports/final.md"]),
            ]
        }
        with patch.object(planner, "_run_plan_turn", side_effect=[
            json.dumps(proposal), '{"verdict":"OK","issues":[]}',
        ]) as ask:
            result = planner.plan("conv", "Implement a verifiable review workflow")
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(result[-1]["success_criteria"], ["Document verified result"])
        self.assertEqual(result[-1]["depends_on"], ["T01"])

    def test_planner_requires_ordered_dependencies_and_final_item(self):
        planner = ContractPlanner(
            SimpleNamespace(canonical_root=Path(self.tmp.name))
        )
        unknown = {
            "items": [
                _item("T01", depends_on=["missing"]),
                _item("FINAL", kind="final", depends_on=["T01"]),
            ]
        }
        with self.assertRaises(ValueError):
            planner.validate(unknown)

        no_final = {"items": [_item("T01")]}
        with self.assertRaises(ValueError):
            planner.validate(no_final)

        final_only = {"items": [_item("FINAL", kind="final")]}
        with self.assertRaisesRegex(ValueError, "at least one task plus FINAL"):
            planner.validate(final_only)

    def test_high_risk_plan_is_locally_validated_before_acceptance(self):
        runtime = SimpleNamespace(
            canonical_root=Path(self.tmp.name),
            workspace_id="ws",
            processor=SimpleNamespace(),
        )
        planner = ContractPlanner(runtime)
        risky = {
            "items": [
                _item("T01", paths=["security/policy.py"]),
                _item("FINAL", kind="final", depends_on=["T01"]),
            ]
        }
        responses = (
            json.dumps(risky),
            '{"verdict":"OK","issues":[]}',
        )
        with patch.object(
            planner, "_run_plan_turn", side_effect=responses
        ) as run:
            items = planner.plan("conv", "Harden the security policy")
        self.assertEqual(items[0]["local_id"], "T01")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(items[0]["paths"], ["security/policy.py"])

    def test_long_high_risk_contract_delegates_token_limits_to_webchat(self):
        # A WebChat prompt may exceed local profile placeholders and turn token
        # quotas. Local acceptance must retain the entire objective without another model turn.
        objective = ("Implement authentication and isolated user journeys. " * 700).strip()
        tasks = [
            _item(f"T{index:02}", paths=["src/auth/domain.ts"])
            for index in range(1, 8)
        ]
        for item in tasks:
            item["prompt"] = "Implement the scoped domain behavior. " * 9
            item["validation_prompt"] = "Verify authorization and acceptance criteria. " * 4
            item["success_criteria"] = ["Role boundaries hold", "Domain behavior works"]
        payload = {"items": [*tasks, _item("FINAL", kind="final", depends_on=["T07"])]}
        dispatched = []
        allocations = []

        self_outer = self

        class Client:
            profile = ModelProfile(
                backend="kitt-reverse-proxy", protocol="kitt-reverse-proxy",
                model="gemini-web", base_url="http://127.0.0.1:3000",
                context_window=8192, max_output_tokens=4096, supports_tools=True,
            )

            def chat_stream(self, messages, **kwargs):
                self_outer.assertFalse(kwargs.get("tools"))
                self_outer.assertFalse(kwargs.get("tool_definitions"))
                dispatched.append(messages[-1]["content"])
                self_outer.assertNotIn("max_prompt_tokens", kwargs["request_metadata"])
                if len(dispatched) == 1:
                    yield _as_json_result(payload)
                else:
                    yield _as_json_result({"verdict": "OK", "issues": []})

        processor = build_turn_processor(
            root_dir=self.tmp.name, workspace_id="ws", execution_client=Client(),
            config=RuntimeConfig(history_enabled=False, persistence_enabled=False,
                max_input_tokens_per_turn=1, max_output_tokens_per_turn=1, max_total_tokens_per_turn=1),
            event_callback=lambda name, payload: allocations.append(payload["allocated"])
            if name == "BudgetApplied" else None,
        )
        try:
            planner = ContractPlanner(SimpleNamespace(
                canonical_root=Path(self.tmp.name), workspace_id="ws", processor=processor,
            ))
            accepted = planner.plan("conv", objective)
            self.assertEqual(len(accepted), 8)
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(len(allocations), 1)
            for allocation in allocations:
                self.assertGreater(allocation["total_input_tokens"], 8192)
                self.assertEqual(allocation["reserved_output_tokens"], 0)
            self.assertIn(objective, dispatched[0])
        finally:
            processor.close()
            processor.registry.close()

    def test_native_oversized_prompt_fails_with_scoped_diagnostic_without_prompt_content(self):
        profile = ModelProfile(
            backend="kitt-reverse-proxy", protocol="kitt-reverse-proxy",
            model="gemini-web", base_url="http://127.0.0.1:3000",
            context_window=8192, max_output_tokens=4096, supports_tools=True,
        )
        processor = build_turn_processor(
            root_dir=self.tmp.name, workspace_id="ws",
            execution_client=SimpleNamespace(profile=profile),
            config=RuntimeConfig(history_enabled=False, persistence_enabled=False),
        )
        command = TurnCommand("conv", "PRIVATE_REQUEST " * 2000, mode="plan", no_history=True)
        try:
            native = ModelProfile(backend="ollama", protocol="ollama-chat", model="native", context_window=8192, max_output_tokens=4096)
            with patch.object(processor, "_resolve_execution_profile", return_value=("native", native, None, None)):
                with self.assertLogs("kitt.core.turn_processor", level="DEBUG") as captured:
                    events = list(processor.run_turn(command))
            self.assertIsInstance(events[-1], TurnFailed)
            self.assertEqual(events[-1].turn_id, command.turn_id)
            failure = next(record for record in captured.records if record.msg == "turn.failure")
            self.assertEqual(failure.extra_data["turn_id"], command.turn_id)
            self.assertEqual(failure.extra_data["error_type"], "PromptTooLargeError")
            self.assertNotIn("PRIVATE_REQUEST", str(failure.extra_data))
        finally:
            processor.close()
            processor.registry.close()

    def test_webchat_goal_ignores_token_quota_but_keeps_turn_limit(self):
        managed = [True]
        scheduler = GoalScheduler(self.db, self.goals, token_budget_enforced=lambda: not managed[0])
        goal = replace(self._contract(), token_budget=1, tokens_used=50_000)
        self.assertIsNone(scheduler._budget_reason(goal, time.time()))
        managed[0] = False
        self.assertEqual(scheduler._budget_reason(goal, time.time()), "token budget exceeded")
        managed[0] = True
        exhausted = replace(goal, turns_used=goal.max_turns)
        self.assertEqual(scheduler._budget_reason(exhausted, time.time()), "turn budget exceeded")

    def test_uncertain_proxy_submission_and_sandbox_block_do_not_retry(self):
        self.assertTrue(GoalStepExecutor._ambiguous_webchat_capture(
            "KITT reverse proxy stream timed out with unknown submission state; "
            "do not automatically replay the logical request."
        ))
        self.assertTrue(GoalStepExecutor._ambiguous_webchat_capture(
            "KITT reverse proxy returned an ambiguous request timeout; "
            "do not automatically replay a possibly submitted WebChat turn."
        ))
        self.assertEqual(GoalStepExecutor._blocked_category(
            "Command sandbox unavailable: Strong sandbox profile workspace-write "
            "requires functional bubblewrap >= 0.12"
        ), "ENVIRONMENT")

    def test_repeat_policy_or_environment_failure_never_enters_goal_retry(self):
        self.assertEqual(
            GoalStepExecutor._blocked_category(
                "Repeated host operation cannot run in the current sandbox: "
                "requires functional bubblewrap >= 0.12"
            ), "ENVIRONMENT"
        )
        self.assertEqual(
            GoalStepExecutor._blocked_category(
                "Host policy already denied this exact tool action."
            ), "POLICY"
        )

    def test_budget_checkpoint_is_a_resumable_goal_block(self):
        self.assertEqual(
            GoalStepExecutor._blocked_category(
                "Execution budget checkpoint: tool call budget exceeded"
            ),
            "RESOLVABLE",
        )
        self.assertEqual(
            GoalStepExecutor._blocked_category(
                "Execution denied by PolicyEngine for process.run"
            ),
            "POLICY",
        )

    def test_finished_uncorrelated_webchat_is_not_automatically_replayed(self):
        error = ("KITT reverse proxy returned a recoverable model response error: "
                 "ui_capture_unverified: Browser response cannot be attributed")
        self.assertTrue(GoalStepExecutor._ambiguous_webchat_capture(error))
        self.assertFalse(GoalStepExecutor._ambiguous_webchat_capture(
            "KITT reverse proxy returned ui_rate_limit"
        ))

    def test_empty_model_action_requires_explicit_resume_after_failover(self):
        error = (
            "KITT reverse proxy: agent_contract_empty_action: "
            "Provider returned an empty action with no decision to repair; "
            "no host tool was executed."
        )
        self.assertTrue(GoalStepExecutor._provider_no_action(error))
        self.assertFalse(GoalStepExecutor._provider_no_action(
            "A README mentioned agent_contract_empty_action but did not run."
        ))
        self.assertFalse(GoalStepExecutor._provider_no_action(
            "KITT reverse proxy: ui_capture_unverified: unmatched response"
        ))
        goal = self._contract()
        calls = []

        def executor(_goal, **_kwargs):
            calls.append("provider")
            return {
                "status": "BLOCKED" if GoalStepExecutor._provider_no_action(error) else "FAILED",
                "tokens": 0,
                "cost": 0.0,
                "error": error,
                "block_reason": "ENVIRONMENT",
            }

        scheduler = GoalScheduler(
            self.db, self.goals, runtime_step_executor=executor,
            poll_interval_seconds=0.01,
        )
        scheduler.schedule_goal(goal.id, heartbeat_enabled=True)
        self.assertEqual(scheduler.check_and_execute_due()[0]["status"], "BLOCKED")
        self.assertEqual(scheduler.check_and_execute_due(), [])
        self.assertEqual(calls, ["provider"])
        self.assertEqual(self.goals.get(goal.id).retries_used, 0)
        self.assertEqual(self.goals.contract_items(goal.id)[0].status, "BLOCKED")

    def test_capture_timeout_requires_explicit_resume_and_consumes_no_global_retries(self):
        error = (
            "KITT reverse proxy: ui_timeout: ChatGPT finished, but no fresh "
            "assistant response was captured. No model action was received or executed."
        )
        self.assertTrue(GoalStepExecutor._ambiguous_webchat_capture(error))
        self.assertFalse(GoalStepExecutor._ambiguous_webchat_capture(
            "KITT reverse proxy: ui_timeout: unrelated network failure"
        ))
        self.assertFalse(GoalStepExecutor._ambiguous_webchat_capture(
            "A test script printed ui_timeout and No model action was received or executed"
        ))

        goal = self._contract()
        count = [0]

        def executor(_goal, **_kwargs):
            count[0] += 1
            return {
                "status": "BLOCKED" if GoalStepExecutor._ambiguous_webchat_capture(error) else "FAILED",
                "tokens": 0,
                "cost": 0.0,
                "error": error,
                "block_reason": "ENVIRONMENT",
            }

        scheduler = GoalScheduler(
            self.db, self.goals, runtime_step_executor=executor,
            poll_interval_seconds=0.01,
        )
        scheduler.schedule_goal(goal.id, heartbeat_enabled=True)
        self.assertEqual(scheduler.check_and_execute_due()[0]["status"], "BLOCKED")
        self.assertEqual(self.goals.get(goal.id).retries_used, 0)
        self.assertEqual(self.goals.get(goal.id).failures_used, 0)
        # No repeated WebChat submission without operator action.
        self.assertEqual(scheduler.check_and_execute_due(), [])
        self.assertEqual(count[0], 1)
        blocked = self.goals.contract_items(goal.id)
        self.assertEqual(blocked[0].status, "BLOCKED")
        resumed = self.goals.resume_contract(goal.id, conversation_id="conv")
        self.assertEqual(resumed.local_id, "T01")
        self.assertEqual(self.goals.contract_items(goal.id)[0].status, "PENDING")

    def test_scheduler_commits_terminal_host_block_without_global_retry(self):
        goal = self._contract()

        def executor(_goal, **_kwargs):
            return {
                "status": "BLOCKED",
                "tokens": 0,
                "cost": 0.0,
                "error": "Write capability is not granted",
                "block_reason": "POLICY",
            }

        scheduler = GoalScheduler(
            self.db,
            self.goals,
            runtime_step_executor=executor,
            poll_interval_seconds=0.01,
        )
        scheduler.schedule_goal(goal.id, heartbeat_enabled=True)
        result = scheduler.check_and_execute_due()
        self.assertEqual(result[0]["status"], "BLOCKED")
        updated = self.goals.get(goal.id)
        self.assertEqual(updated.state, "FAILED")
        self.assertEqual(updated.retries_used, 0)
        self.assertEqual(updated.failures_used, 0)

    def test_goal_contract_turn_defers_completion_to_outer_verifier_without_task_plan(self):
        class Plans:
            def inspect(self, _conversation_id, _turn_id):
                return None

        security = SimpleNamespace(principal_type="GOAL")
        self.assertTrue(
            _goal_contract_uses_outer_verification(
                Plans(), security, "conv", "turn-goal"
            )
        )
        self.assertFalse(
            _goal_contract_uses_outer_verification(
                Plans(),
                SimpleNamespace(principal_type="USER"),
                "conv",
                "turn-user",
            )
        )

        class NestedPlans:
            def inspect(self, _conversation_id, _turn_id):
                return {"tasks": []}

        self.assertFalse(
            _goal_contract_uses_outer_verification(
                NestedPlans(), security, "conv", "turn-goal"
            )
        )

    def test_goal_first_turn_requires_host_tool_but_approved_resume_does_not(self):
        class Plans:
            def inspect(self, _conversation_id, _turn_id):
                return None

        base = dict(
            route="agent-loop",
            security_context=SimpleNamespace(principal_type="GOAL"),
            enabled_tools=["kitt_runtime"],
            tool_calls=0,
            plans=Plans(),
            conversation_id="conv",
            turn_id="turn-goal",
            prompt="Inspect workspace and record reports/environment.json",
        )
        self.assertTrue(_goal_needs_first_host_action(**base))
        self.assertFalse(_goal_needs_first_host_action(**{**base, "tool_calls": 1}))
        self.assertFalse(_goal_needs_first_host_action(**{**base, "enabled_tools": []}))
        self.assertFalse(_goal_needs_first_host_action(**{**base, "route": "ask"}))
        self.assertFalse(_goal_needs_first_host_action(**{
            **base,
            "security_context": SimpleNamespace(principal_type="USER"),
        }))
        self.assertFalse(_goal_needs_first_host_action(**{
            **base,
            "prompt": "Continue the existing persistent goal after an approved host action. The approved action already succeeded.",
        }))

    def test_goal_contract_omits_task_plan_host_context_without_nested_plan(self):
        original = {"schema_version": 1, "segments": [{"id": "base"}]}

        class Plans:
            def __init__(self, plan):
                self.plan = plan
                self.context_calls = 0

            def inspect(self, _conversation_id, _turn_id):
                return self.plan

            def context(self, envelope, _conversation_id, _turn_id):
                self.context_calls += 1
                return {**envelope, "task_plan_context": True}

        no_plan = Plans(None)
        result = _task_plan_context(
            no_plan,
            SimpleNamespace(principal_type="GOAL"),
            original,
            "conv",
            "turn-goal",
        )
        self.assertIs(result, original)
        self.assertEqual(no_plan.context_calls, 0)

        real_plan = Plans({"tasks": []})
        result = _task_plan_context(
            real_plan,
            SimpleNamespace(principal_type="GOAL"),
            original,
            "conv",
            "turn-goal",
        )
        self.assertTrue(result["task_plan_context"])
        self.assertEqual(real_plan.context_calls, 1)

        user_turn = Plans(None)
        result = _task_plan_context(
            user_turn,
            SimpleNamespace(principal_type="USER"),
            original,
            "conv",
            "turn-user",
        )
        self.assertTrue(result["task_plan_context"])
        self.assertEqual(user_turn.context_calls, 1)

    def test_runtime_write_path_is_included_in_goal_review(self):
        from kitt.goals.review_snapshot import paths_from_tool_start
        event = SimpleNamespace(
            tool_name="kitt_runtime",
            args={"operation": "repo.write_file",
                  "arguments": {"path": "reports/t01-win32u-inventory.py",
                                "content": "print(1)"}},
        )
        self.assertEqual(
            paths_from_tool_start(SimpleNamespace(), event),
            ["reports/t01-win32u-inventory.py"],
        )
        event.args["arguments"]["path"] = "reports/t01-verification.md"
        self.assertEqual(
            paths_from_tool_start(SimpleNamespace(), event),
            ["reports/t01-verification.md"],
        )

    def test_previous_host_reads_survive_new_goal_turn_and_mutations_invalidate(self):
        state = RuntimeStateStore(self.db, "ws", "conv")
        journal = GoalEvidenceJournal(state, "goal_1", "T01")
        args = {"operation": "repo.read", "arguments": {"path": "reports/generator.py"}}
        journal.observe("kitt_runtime", args, success=True, output="def parse(): pass")
        journal.observe("kitt_runtime", args, success=True,
                        output='{"deduplicated":true,"unchanged":true}')
        resumed = GoalEvidenceJournal(state, "goal_1", "T01").context()
        self.assertIn("def parse(): pass", resumed)
        self.assertNotIn("deduplicated", resumed)
        runtime = SimpleNamespace(goals=SimpleNamespace(
            contract_items=lambda _id: [
                SimpleNamespace(local_id="T01", status="RUNNING")
            ]
        ))
        step = ContractStep(
            item=SimpleNamespace(local_id="T01"),
            goal=SimpleNamespace(objective="Implement parser"), 
            completion_key="completion", completion_state=None,
        )
        prompt = build_contract_prompt(
            runtime, SimpleNamespace(id="goal_1"), step, None,
            previous_evidence=resumed,
        )
        self.assertIn("def parse(): pass", prompt)
        journal.observe("kitt_runtime",
                        {"operation": "patch.apply", "arguments": {"patch": "..."}},
                        success=True, output="patched",
                        changed_paths=["reports/generator.py"])
        self.assertNotIn("def parse(): pass", journal.context())

    def test_batch_reads_are_recovered_even_if_a_sibling_read_failed(self):
        state = RuntimeStateStore(self.db, "ws", "conv")
        journal = GoalEvidenceJournal(state, "goal_1", "T02")
        calls = {"operation": "repo.batch_read", "arguments": {"calls": [
            {"id": "a", "operation": "repo.read", "arguments": {"path": "reports/a.py"}},
            {"id": "b", "operation": "repo.read", "arguments": {"path": "reports/b.py"}},
        ]}}
        journal.observe("kitt_runtime", calls, success=False, output=json.dumps({
            "calls": [
                {"id": "a", "operation": "repo.read", "success": True, "data": "A evidence"},
                {"id": "b", "operation": "repo.read", "success": False, "error": "not found"},
            ]
        }))
        context = journal.context()
        self.assertIn("A evidence", context)
        self.assertNotIn("reports/b.py", context)

    def test_search_and_context_map_receipts_survive_goal_retry(self):
        state = RuntimeStateStore(self.db, "ws", "conv")
        journal = GoalEvidenceJournal(state, "goal_search", "T01")
        for query, text in (("NtUserFoo", "first location"), ("NtUserBar", "second location")):
            journal.observe(
                "kitt_runtime",
                {"operation": "repo.search", "arguments": {"query": query}},
                success=True, output=text,
            )
        journal.observe(
            "kitt_runtime",
            {"operation": "repo.context_map", "arguments": {"query": "win32u"}},
            success=True, output="native module hierarchy",
        )
        resumed = GoalEvidenceJournal(state, "goal_search", "T01").context()
        self.assertIn("first location", resumed)
        self.assertIn("second location", resumed)
        self.assertIn("native module hierarchy", resumed)
        journal.observe(
            "kitt_runtime",
            {"operation": "repo.write_file", "arguments": {"path": "dlls/win32u/foo.c"}},
            success=True, output="updated", changed_paths=["dlls/win32u/foo.c"],
        )
        self.assertNotIn("first location", journal.context())
        self.assertNotIn("native module hierarchy", journal.context())

    def test_readonly_flow_receipt_survives_new_turn_but_invalidates_on_edit(self):
        state = RuntimeStateStore(self.db, "ws", "conv")
        journal = GoalEvidenceJournal(state, "goal_flow", "T01")
        args = {"operation": "flow.execute", "arguments": {
            "steps": [{"id": "a", "operation": "repo.search",
                       "arguments": {"query": "win32u"}}], "max_tokens": 200,
        }}
        journal.observe("kitt_runtime", args, success=True,
                        output='{"result":"resolved target symbol","tool_calls":1}')
        self.assertIn("resolved target symbol",
                      GoalEvidenceJournal(state, "goal_flow", "T01").context())
        journal.observe("kitt_runtime", {
            "operation": "patch.apply", "arguments": {"patch": "change"}
        }, success=True, output="patched", changed_paths=["dlls/win32u/foo.c"])
        self.assertNotIn("resolved target symbol", journal.context())

    def test_readonly_flow_preserves_prior_goal_file_evidence(self):
        state = RuntimeStateStore(self.db, "ws", "conv")
        journal = GoalEvidenceJournal(state, "goal_2", "T03")
        journal.observe("kitt_runtime",
                        {"operation": "repo.read", "arguments": {"path": "src/win32u.c"}},
                        success=True, output="existing exported signature")
        for operation in ("flow.execute", "program.execute"):
            journal.observe("kitt_runtime",
                            {"operation": operation, "arguments": {"steps": []}},
                            success=True, output='{"result":[]}', changed_paths=[])
            self.assertIn("existing exported signature", journal.context())

    def test_contract_step_prompt_rejects_nested_task_plan_verification(self):
        item = SimpleNamespace(local_id="T01", status="RUNNING")
        runtime = SimpleNamespace(
            goals=SimpleNamespace(
                contract_items=lambda _goal_id: [
                    item,
                    SimpleNamespace(local_id="FINAL", status="PENDING"),
                ]
            )
        )
        goal = SimpleNamespace(id="goal-1")
        step = ContractStep(
            item=item,
            goal=SimpleNamespace(objective="Implement the current slice."),
            completion_key="completion",
            completion_state=None,
        )
        prompt = build_contract_prompt(runtime, goal, step, None)
        self.assertIn("do not call plan.submit/plan.verify", prompt)
        self.assertIn("post-turn checks", prompt)

    def test_validation_report_is_fail_closed(self):
        malformed = parse_validation_report("not a report")
        self.assertFalse(malformed.ok)

        no_evidence = parse_validation_report(
            '{"verdict":"OK","evidence":[],"issues":[]}'
        )
        self.assertFalse(no_evidence.ok)

        ok = parse_validation_report(
            '{"verdict":"OK","evidence":["pytest passed"],"issues":[]}'
        )
        self.assertTrue(ok.ok)
        for invalid in ('KITT_VALIDATION_REPORT: {"verdict":"OK","evidence":["passed"],"issues":[]}',
                        '{"verdict":"FAIL","verdict":"OK","evidence":["passed"],"issues":[]}',
                        '{"verdict":"OK","evidence":["passed"],"issues":[]} trailing prose'):
            self.assertFalse(parse_validation_report(invalid).ok)

    def test_host_check_receipt_does_not_need_executor_report(self):
        class Processor:
            def __init__(self, execution_response):
                self.execution_response = execution_response
                self.commands = []

            def run_turn(self, command):
                self.commands.append(command)
                if command.mode == "auto":
                    yield TurnCompleted(response=self.execution_response)
                else:
                    yield TurnCompleted(response=_as_json_result({
                        "verdict": "OK",
                        "evidence": ["host ran the requested tests"],
                        "issues": [],
                    }))

        root = Path(self.tmp.name)
        (root / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
        (root / "tests").mkdir()
        for case, criteria, check_ids, decision, expected, error_text in (
            ("real host pass", ["python.tests"], ["python.tests"], "ALLOW", "ITEM_DONE", ""),
            ("plain report cannot prove semantics", ["No duplicate dependency declarations"],
             ["python.tests"], "ALLOW", "INCOMPLETE", "Missing or invalid structured completion report."),
            ("similar names cannot imply semantic evidence", ["python.tests and no duplicates"],
             ["python.tests"], "ALLOW", "INCOMPLETE", "Missing or invalid structured completion report."),
            ("unrequired ID is still a semantic criterion", ["python.tests"], [],
             "ALLOW", "INCOMPLETE", "Missing or invalid structured completion report."),
            ("unavailable required check cannot pass", ["java.compile"], ["java.compile"],
             "ALLOW", "INCOMPLETE", "Unavailable verification steps: java.compile"),
            ("denied host check cannot be overridden", ["python.tests"], ["python.tests"],
             "DENY", "INCOMPLETE", "Host policy rejected verification step python.tests: DENY"),
        ):
            with self.subTest(case=case):
                goal = self.goals.create_contract(
                    "conv", f"Complete the request: {case}",
                    [
                        _item("T01", criteria=criteria, check_ids=check_ids, paths=["module.py"]),
                        _item("FINAL", kind="final", depends_on=["T01"]),
                    ],
                    ["process.run", "repo.read"], None, 1800, 3,
                )
                process_calls = []

                def run(argv, **kwargs):
                    process_calls.append(argv)
                    return SimpleNamespace(returncode=0, stdout="tests passed")

                processor = Processor(
                    _as_json_result({
                        "status": "SUCCEEDED",
                        "criteria": [{"criterion": "python.tests", "satisfied": True, "evidence": "claimed"}],
                    }) if decision == "DENY" else "Implementation finished."
                )
                runtime = SimpleNamespace(
                    canonical_root=root,
                    database=self.db,
                    workspace_id="ws",
                    goals=self.goals,
                    processor=processor,
                    policy=SimpleNamespace(
                        autonomy=SimpleNamespace(level="balanced"),
                        evaluate_tool=lambda *args, **kwargs: decision,
                    ),
                    registry=SimpleNamespace(process_runner=SimpleNamespace(run=run)),
                )
                result = GoalStepExecutor(lambda: runtime)(goal)
                self.assertEqual(result["status"], expected)
                if expected == "ITEM_DONE":
                    self.assertTrue(result["verification"]["success"])
                    self.assertEqual(len(process_calls), 1)
                    self.assertEqual(len(processor.commands), 2)
                    self.assertNotIn("Final example:", processor.commands[0].prompt)
                    self.assertIn("Required acceptance criteria:\n- python.tests", processor.commands[1].prompt)
                else:
                    self.assertIn(error_text, result["error"])
                    self.assertEqual(len(processor.commands), 1)
                if decision == "DENY":
                    self.assertFalse(process_calls)
                    self.assertIn("Host verification failed:\n- [deterministic]", result["error"])
                    self.assertNotIn(r"failed:\n", result["error"])

    def test_shell_goal_report_example_decodes_through_shell_wire(self):
        from kitt.domain.shell_facade import parse_shell_response

        goal = SimpleNamespace(success_criteria=["POM has no duplicate declarations"], gates=[])
        engine = AutonomousCompletionEngine()
        for state, marker in (
            (None, "Final example:\n"),
            ({"feedback": "missing evidence", "iteration": 1}, "Shell final example: "),
        ):
            prompt = engine.build_execution_prompt(goal, "Fix the POM.", state, shell_wire=True)
            sample = prompt.split(marker, 1)[1].splitlines()[0]
            decoded = parse_shell_response(sample)
            self.assertIsInstance(decoded, str)
            self.assertEqual(parse_structured_result(decoded)["status"], "SUCCEEDED")

    def test_structured_results_have_one_shared_strict_decode_boundary(self):
        payload = {"summary": 'Preserve "quotes", tabs\tand newlines\n', "nested": {"value": True}}
        raw = json.dumps(payload)
        fenced = f"```json\n{raw}\n```"
        self.assertEqual(parse_structured_result(fenced), payload)
        self.assertEqual(AutonomousCompletionEngine._extract_report(raw), payload)
        self.assertEqual(AdversarialCodeReviewer._extract_payload(raw), payload)
        for invalid in (raw + raw, 'Prefix: ' + raw, '{"summary":"first","summary":"second"}', '[]', '{"value":NaN}'):
            with self.assertRaises(ValueError):
                parse_structured_result(invalid)
            self.assertIsNone(AutonomousCompletionEngine._extract_report(invalid))
            self.assertIsNone(AdversarialCodeReviewer._extract_payload(invalid))

    def test_final_validation_receives_original_user_request(self):
        class Processor:
            def __init__(self):
                self.command = None

            def run_turn(self, command):
                self.command = command
                yield TurnCompleted(
                    response=(
                        '{"verdict":"OK","evidence":["workspace inspected"],"issues":[]}'
                    )
                )

        processor = Processor()
        runtime = SimpleNamespace(workspace_id="ws", processor=processor, database=self.db)
        goal = SimpleNamespace(
            id="goal-1",
            conversation_id="conv",
            objective="Keep audit logging and migrate the API.",
        )
        item = SimpleNamespace(
            kind="final",
            local_id="FINAL",
            title="Final validation",
            validation_prompt="Validate the integrated result.",
            paths=["src/domain.ts"],
        )

        report, _, _ = ContractValidator(runtime).validate(
            goal=goal,
            item=item,
            deterministic_evidence="checks passed",
            changed_paths=[],
            snapshot="",
        )

        self.assertTrue(report.ok)
        self.assertIn(goal.objective, processor.command.prompt)
        self.assertTrue(processor.command.no_history)
        self.assertIn("src/domain.ts", processor.command.explicit_files)
        prompt = processor.command.prompt
        example = prompt.split("FAIL example:\n", 1)[1]
        failure = parse_validation_report(example)
        self.assertFalse(failure.ok)
        self.assertEqual(failure.issues[0]["severity"], "P1")
        self.assertNotIn("K2 F", prompt)
        completion = AutonomousCompletionEngine().build_execution_prompt(
            SimpleNamespace(success_criteria=["Compile domain models"], gates=[]), "Implement models"
        )
        example = completion.split("Final example:\n", 1)[1].split("\n",1)[0]
        self.assertEqual(decode_json_object(example)["criteria"][0]["satisfied"], True)
        self.assertNotIn("K2 F", completion)
        self.assertIn("EXECUTION FIRST", completion)
        self.assertIn('"action":"use_tool"', completion)
        self.assertIn("Only AFTER the required host tool actions", completion)


    def test_contract_creation_is_atomic_and_guards_success(self):
        goal = self._contract(max_attempts=4)
        items = self.goals.contract_items(goal.id)
        self.assertEqual(len(items), 2)
        self.assertEqual(goal.max_turns, 8)
        with self.assertRaises(ValueError):
            self.goals.finish(goal.id, True)

        legacy = self.goals.create("conv", "legacy goal")
        finished = self.goals.finish(legacy.id, True)
        self.assertEqual(finished.state, "SUCCEEDED")

    def test_scheduler_advances_only_after_done_and_finishes_all_items(self):
        goal = self._contract()
        calls = []

        def executor(current_goal, **_kwargs):
            current = self.goals.current_item(current_goal.id)
            calls.append(current.local_id)
            result = _done_result(["kitt/a.py"])
            result["tokens"] = 1
            return result

        scheduler = GoalScheduler(
            self.db,
            self.goals,
            runtime_step_executor=executor,
            poll_interval_seconds=0.01,
        )
        scheduler.schedule_goal(goal.id, heartbeat_enabled=True)

        first = scheduler.check_and_execute_due()
        self.assertEqual(first[0]["status"], "ITEM_DONE")
        after_first = self.goals.get(goal.id)
        self.assertEqual(after_first.state, "ACTIVE")
        self.assertEqual(
            [item.status for item in self.goals.contract_items(goal.id)],
            ["DONE", "PENDING"],
        )

        second = scheduler.check_and_execute_due()
        self.assertEqual(second[0]["status"], "ITEM_DONE")
        self.assertEqual(self.goals.get(goal.id).state, "SUCCEEDED")
        self.assertEqual(calls, ["T01", "FINAL"])
        self.assertTrue(self.goals.contract_complete(goal.id))

    def test_cross_turn_no_progress_persists_and_stops_automatic_requeue(self):
        from kitt.core.progress_tracker import CROSS_TURN_STALL_REASON
        from kitt.core.turn_events import TurnBlocked

        goal = self._contract()
        scope = RuntimeStateStore(self.db, "ws", "conv")
        key = f"goal.progress:{goal.id}"
        # A saved digest from a different item cannot satisfy the current one.
        scope.set(key, {"item": "old-item", "receipts": [
            ["other-turn", "read-action", "same-result", ""],
        ]})
        run_turns = []

        def run_turn(command):
            run_turns.append(command.turn_id)
            history = command.progress_history
            if len(run_turns) == 1:
                assert history.snapshot() == []
                assert not history.observe(command.turn_id, "read-action", "same-result", None)
                assert not history.observe(command.turn_id, "read-action", "same-result", None)
                yield TurnBlocked(reason="Execution budget checkpoint: fixture")
            elif len(run_turns) == 2:
                assert history.observe(command.turn_id, "read-action", "same-result", None)
                yield TurnBlocked(reason=CROSS_TURN_STALL_REASON)
            else:
                assert history.snapshot() == []
                assert not history.observe(command.turn_id, "read-action", "same-result", None)
                yield TurnBlocked(reason="Execution budget checkpoint: resumed manually")

        runtime = SimpleNamespace(
            database=self.db,
            workspace_id="ws",
            goals=self.goals,
            registry=SimpleNamespace(process_runner=object()),
            processor=SimpleNamespace(run_turn=run_turn),
            policy=SimpleNamespace(autonomy=SimpleNamespace(level="manual")),
        )
        scheduler = GoalScheduler(
            self.db, self.goals,
            runtime_step_executor=GoalStepExecutor(lambda: runtime),
            poll_interval_seconds=0.01,
        )
        scheduler.schedule_goal(goal.id, heartbeat_enabled=True)
        self.assertEqual(scheduler.check_and_execute_due()[0]["status"], "INCOMPLETE")
        self.assertEqual(len(scope.get(key)["receipts"]), 2)
        with self.db.get_connection() as connection:
            connection.execute("UPDATE goals SET next_run_at=0 WHERE id=?", (goal.id,))

        step = scheduler.check_and_execute_due()[0]
        self.assertEqual(step["status"], "BLOCKED")
        self.assertEqual(step["result"]["block_reason"], "NO_PROGRESS")
        self.assertTrue(self.goals.get(goal.id).last_error.startswith(CROSS_TURN_STALL_REASON))
        self.assertEqual(scheduler.check_and_execute_due(), [])
        self.assertEqual(len(run_turns), 2)

        self.assertIsNotNone(self.goals.resume_contract(goal.id))
        self.assertEqual(scheduler.check_and_execute_due()[0]["status"], "INCOMPLETE")
        self.assertEqual(len(scope.get(key)["receipts"]), 1)

    def test_budget_checkpoint_resumes_with_latest_diagnostic_and_stops_exact_replay(self):
        from kitt.core.turn_events import ToolStarted, ToolCompleted, TurnBlocked
        from kitt.core.progress_tracker import CROSS_TURN_STALL_REASON

        goal = self._contract()
        prompts = []
        budgets = {}
        writes = {"operation": "process.run", "arguments": {
            "argv": ["sh", "-c", "cat > src/A.java <<'EOF'\nclass A {}\nEOF"],
        }}
        tests = {"operation": "process.run", "arguments": {
            "argv": ["sh", "-c", "which mvn && mvn test -Dtest=CnpjValidatorTest -Dsurefire.useFile=false 2>&1 | tail -40"],
        }}

        def run_turn(command):
            prompts.append(command.prompt)
            budgets[command.turn_id] = SimpleNamespace(snapshot=lambda: {
                "usage": {"total_tokens": 123, "cost": 0.01},
            })
            for index, args in enumerate((writes, tests)):
                call_id = str(index)
                yield ToolStarted(tool_name="kitt_runtime", args=args, call_id=call_id)
                yield ToolCompleted(
                    tool_name="kitt_runtime", call_id=call_id,
                    success=index == 0, output=json.dumps({"stdout": "" if index == 0 else
                        "[ERROR] CnpjValidatorTest.acceptsValidCnpj:22 expected: <true> but was: <false>"}),
                    error=None if index == 0 else "Sandbox command failed",
                )
            yield TurnBlocked(reason="Execution budget checkpoint: model call budget exceeded")

        runtime = SimpleNamespace(
            database=self.db, workspace_id="ws", goals=self.goals,
            registry=SimpleNamespace(process_runner=object()),
            processor=SimpleNamespace(run_turn=run_turn, execution_budgets=budgets),
            policy=SimpleNamespace(autonomy=SimpleNamespace(level="manual")),
        )
        scheduler = GoalScheduler(self.db, self.goals,
            runtime_step_executor=GoalStepExecutor(lambda: runtime), poll_interval_seconds=0.01)
        scheduler.schedule_goal(goal.id, heartbeat_enabled=True)
        assert scheduler.check_and_execute_due()[0]["status"] == "INCOMPLETE"
        with self.db.get_connection() as connection:
            connection.execute("UPDATE goals SET next_run_at=0 WHERE id=?", (goal.id,))
        next_step = scheduler.check_and_execute_due()[0]
        assert "[KITT BUDGET CONTINUATION" in prompts[1]
        assert "CnpjValidatorTest.acceptsValidCnpj:22" in prompts[1]
        assert "Do not restart the item" in prompts[1]
        assert "class A {}" not in prompts[1]
        assert next_step["status"] == "BLOCKED"
        assert next_step["result"]["error"].startswith(CROSS_TURN_STALL_REASON)
        assert scheduler.check_and_execute_due() == []
        assert len(prompts) == 2
        assert self.goals.get(goal.id).tokens_used == 246

    def test_host_budget_checkpoint_requeues_without_exhausting_item_attempts(self):
        goal = self._contract(max_attempts=1)
        calls = []

        def executor(_goal, **_kwargs):
            calls.append("run")
            if len(calls) == 1:
                return {
                    "status": "INCOMPLETE",
                    "error": "Execution budget checkpoint: host tool call limit reached.",
                    "block_reason": "RESOLVABLE",
                    "tokens": 1,
                    "cost": 0.0,
                }
            return _done_result(["kitt/a.py"])

        scheduler = GoalScheduler(
            self.db, self.goals, runtime_step_executor=executor,
            poll_interval_seconds=0.01,
        )
        scheduler.schedule_goal(goal.id, heartbeat_enabled=True)
        first = scheduler.check_and_execute_due()[0]
        self.assertEqual(first["status"], "INCOMPLETE")
        self.assertEqual(self.goals.get(goal.id).state, "ACTIVE")
        self.assertEqual(self.goals.contract_items(goal.id)[0].attempts, 0)
        self.assertEqual(self.goals.get(goal.id).turns_used, 1)

        self.assertGreater(self.goals.get(goal.id).next_run_at, time.time() + 4)
        with self.db.get_connection() as connection:
            connection.execute("UPDATE goals SET next_run_at=0 WHERE id=?", (goal.id,))
        second = scheduler.check_and_execute_due()[0]
        self.assertEqual(second["status"], "ITEM_DONE")
        self.assertEqual(self.goals.contract_items(goal.id)[0].status, "DONE")
        self.assertEqual(self.goals.contract_items(goal.id)[0].attempts, 1)
        # Continuation still charges the global turn budget.
        self.assertEqual(self.goals.get(goal.id).turns_used, 2)
        self.assertEqual(calls, ["run", "run"])

    def test_budget_checkpoint_requires_host_reason(self):
        goal = self._contract()
        scheduler = GoalScheduler(
            self.db, self.goals, runtime_step_executor=lambda *_a, **_k: {},
        )
        scheduler.schedule_goal(goal.id, heartbeat_enabled=True)
        lease = scheduler._claim(goal.id)
        self.assertIsNotNone(lease)
        item = self.goals.begin_contract_attempt(
            goal.id, lease_id=lease, lease_owner_id=scheduler.worker_id,
        )
        with self.assertRaisesRegex(ValueError, "host budget checkpoint"):
            self.goals.commit_contract_outcome(
                goal.id, item.id, lease_id=lease,
                lease_owner_id=scheduler.worker_id, outcome="CHECKPOINT",
                feedback="ordinary verification failure",
            )

    def test_retry_exhaustion_blocks_item_and_resume_preserves_done_items(self):
        goal = self._contract(max_attempts=1)

        def executor(current_goal, **_kwargs):
            current = self.goals.current_item(current_goal.id)
            if current.local_id == "T01":
                return _done_result()
            return {
                "status": "INCOMPLETE",
                "tokens": 0,
                "cost": 0.0,
                "error": "final validation failed",
            }

        scheduler = GoalScheduler(
            self.db,
            self.goals,
            runtime_step_executor=executor,
            poll_interval_seconds=0.01,
        )
        scheduler.schedule_goal(goal.id, heartbeat_enabled=True)
        scheduler.check_and_execute_due()
        result = scheduler.check_and_execute_due()
        self.assertEqual(result[0]["status"], "ITEM_EXHAUSTED")
        self.assertEqual(self.goals.get(goal.id).state, "FAILED")
        before_resume = self.goals.contract_items(goal.id)
        self.assertEqual(before_resume[0].status, "DONE")
        self.assertEqual(before_resume[1].status, "BLOCKED")

        resumed_item = self.goals.resume_contract(goal.id, conversation_id="conv")
        self.assertEqual(resumed_item.local_id, "FINAL")
        after_resume = self.goals.contract_items(goal.id)
        self.assertEqual(after_resume[0].status, "DONE")
        self.assertEqual(after_resume[1].status, "PENDING")
        self.assertEqual(after_resume[1].attempts, 0)
        self.assertEqual(self.goals.get(goal.id).state, "ACTIVE")

    def test_legacy_goal_policy_denial_pauses_without_replaying(self):
        goal = self.goals.create("conv", "policy failure")
        invoked = []

        def executor(_goal, **_kwargs):
            invoked.append(1)
            raise RuntimeError("Execution denied by PolicyEngine")

        scheduler = GoalScheduler(
            self.db, self.goals, runtime_step_executor=executor,
            poll_interval_seconds=0.01,
        )
        scheduler.schedule_goal(goal.id, heartbeat_enabled=True)
        first = scheduler.check_and_execute_due()
        self.assertEqual(first[0]["status"], "PAUSED_POLICY")
        self.assertEqual(self.goals.get(goal.id).state, "PAUSED")
        self.assertEqual(scheduler.check_and_execute_due(), [])
        self.assertEqual(invoked, [1])

    def test_scheduler_without_executor_does_not_consume_contract_attempt(self):
        goal = self._contract()
        scheduler = GoalScheduler(
            self.db,
            self.goals,
            runtime_step_executor=None,
            poll_interval_seconds=0.01,
        )
        scheduler.schedule_goal(goal.id, heartbeat_enabled=True)
        result = scheduler.check_and_execute_due()
        self.assertEqual(result[0]["status"], "DUE_NO_EXECUTOR")
        self.assertEqual(self.goals.contract_items(goal.id)[0].attempts, 0)

    def test_contract_outcome_requires_current_lease(self):
        goal = self._contract()
        scheduler = GoalScheduler(self.db, self.goals, runtime_step_executor=lambda *_a, **_k: {})
        lease_id = scheduler._claim(goal.id)
        self.assertIsNotNone(lease_id)
        item = self.goals.begin_contract_attempt(
            goal.id,
            lease_id=lease_id,
            lease_owner_id=scheduler.worker_id,
        )
        with self.assertRaises(ContractLeaseError):
            self.goals.commit_contract_outcome(
                goal.id,
                item.id,
                lease_id="stale",
                lease_owner_id=scheduler.worker_id,
                outcome="DONE",
            )

    def test_resume_refuses_active_or_leased_contract(self):
        goal = self._contract()
        with self.assertRaises(ValueError):
            self.goals.resume_contract(goal.id, conversation_id="conv")

        scheduler = GoalScheduler(
            self.db,
            self.goals,
            runtime_step_executor=lambda *_a, **_k: {},
        )
        lease_id = scheduler._claim(goal.id)
        self.assertIsNotNone(lease_id)
        with self.assertRaises((ValueError, ContractLeaseError)):
            self.goals.resume_contract(goal.id, conversation_id="conv")

    def test_cancel_during_planning_and_before_scheduling_starts_no_work(self):
        from kitt.runtime.state import RuntimeStateStore
        from unittest.mock import Mock
        for cancel_phase in ("planning", "creation"):
            with self.subTest(phase=cancel_phase):
                registry = CancellationRegistry()
                scheduler = SimpleNamespace(_running=True, schedule_goal=Mock(return_value=True))
                processor = SimpleNamespace(cancellation_registry=registry)
                runtime = SimpleNamespace(canonical_root=Path(self.tmp.name), database=self.db,
                    workspace_id="ws", goals=self.goals, goal_scheduler=scheduler, processor=processor)
                command = TurnCommand(conversation_id="conv", prompt="implement", turn_id=f"cancel-{cancel_phase}")
                planned = [_item("T01"), _item("FINAL", kind="final")]
                def iter_plan(*args, **kwargs):
                    if cancel_phase == "planning":
                        self.assertTrue(cancel_automatic_contract(runtime, "conv", command.turn_id, "cancel"))
                    if False:
                        yield None
                    return planned
                create = self.goals.create_contract
                def create_then_cancel(*args, **kwargs):
                    goal = create(*args, **kwargs)
                    registry.cancel(command.turn_id)
                    return goal
                with patch("kitt.goals.auto_contract.ContractPlanner.iter_plan", side_effect=iter_plan), patch.object(
                    self.goals, "create_contract", side_effect=create_then_cancel if cancel_phase == "creation" else create,
                ):
                    events = list(iter_automatic_contract(runtime, command))
                self.assertIsInstance(events[-1], TurnCancelled)
                scheduler.schedule_goal.assert_not_called()
                self.assertIsNone(RuntimeStateStore(self.db, "ws", "conv").get(f"auto-contract:{command.turn_id}"))
                if cancel_phase == "creation":
                    self.assertEqual(self.goals.latest_contract("conv").state, "CANCELLED")

    def test_planner_preserves_selected_inputs_and_registers_inner_cancellation(self):
        from kitt.runtime.state import RuntimeStateStore
        registry = CancellationRegistry()
        captured = []
        cancelled = []
        source = TurnCommand(conversation_id="conv", prompt="implement", explicit_files={"selected.py", "reference.png"})
        def run(command):
            captured.append(command)
            self.assertTrue(cancel_automatic_contract(runtime, "conv", source.turn_id, "cancel"))
            yield TurnCompleted(response="should not be accepted")
        def cancel(turn_id, *args, **kwargs):
            cancelled.append(turn_id)
            yield TurnCancelled(reason="cancel")
        runtime = SimpleNamespace(canonical_root=Path(self.tmp.name), database=self.db, workspace_id="ws",
            processor=SimpleNamespace(run_turn=run, cancel_turn=cancel, cancellation_registry=registry))
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            ContractPlanner(runtime).plan("conv", "implement", source_command=source)
        self.assertEqual(captured[0].explicit_files, {"selected.py"})
        self.assertEqual(captured[0].attachments, {"reference.png"})
        self.assertEqual(cancelled, [captured[0].turn_id])
        self.assertTrue(registry.is_cancelled(source.turn_id))

    def test_cancelled_goal_cannot_be_rescheduled(self):
        goal = self._contract()
        self.goals.cancel_contract(goal.id, "cancel", conversation_id="conv")
        scheduler = GoalScheduler(self.db, self.goals, lambda goal: {})
        self.assertFalse(scheduler.schedule_goal(goal.id))
        self.assertEqual(self.goals.get(goal.id).state, "CANCELLED")

    def test_automatic_contract_wraps_normal_auto_turn(self):
        created_goal = SimpleNamespace(
            id="goal-auto",
            conversation_id="conv",
            state="ACTIVE",
            max_wall_seconds=60,
            last_error=None,
        )
        completed_goal = SimpleNamespace(
            id="goal-auto",
            conversation_id="conv",
            state="SUCCEEDED",
            max_wall_seconds=60,
            last_error=None,
        )
        contract_items = [
            SimpleNamespace(
                local_id="T01",
                status="DONE",
                attempts=1,
                max_attempts=5,
                title="Implement",
                last_feedback=None,
            ),
            SimpleNamespace(
                local_id="FINAL",
                status="DONE",
                attempts=1,
                max_attempts=5,
                title="Validate",
                last_feedback=None,
            ),
        ]

        class Goals:
            def __init__(self):
                self.created = None

            def create_contract(self, *args, **kwargs):
                self.created = (args, kwargs)
                return created_goal

            def get(self, _goal_id):
                return completed_goal

            def contract_items(self, _goal_id):
                return contract_items

        test_case = self
        class Scheduler:
            def __init__(self):
                self.scheduled = None
                self._running = True

            def schedule_goal(self, goal_id, **kwargs):
                self.scheduled = (goal_id, kwargs)
                from kitt.runtime.state import RuntimeStateStore
                inputs = RuntimeStateStore(test_case.db, "ws", "conv").get(goal_inputs_key(goal_id))
                test_case.assertEqual(inputs, {"explicit_files": ["selected.py"], "attachments": ["reference.png"], "autonomous_network": True})
                publish_goal_progress(
                    goal_id,
                    ToolStarted(
                        tool_name="repo.read",
                        args={"path": "package.json"},
                        call_id="call-progress",
                    ),
                )
                return True

        from kitt.core.autonomy_policy import AutonomyPolicy
        runtime = SimpleNamespace(
            processor=SimpleNamespace(config=RuntimeConfig(), registry=SimpleNamespace(
                policy=SimpleNamespace(autonomy=AutonomyPolicy.preset("autonomous")))),
            canonical_root=Path(self.tmp.name),
            database=self.db,
            workspace_id="ws",
            goals=Goals(),
            goal_scheduler=Scheduler(),
        )
        command = TurnCommand(
            conversation_id="conv",
            prompt="implement and validate the request",
            mode="auto",
            turn_id="turn-auto",
            explicit_files={"selected.py", "reference.png"},
        )
        planned = [
            _item("T01"),
            _item("FINAL", kind="final", depends_on=["T01"]),
        ]

        def iter_planned(*args, **kwargs):
            if False:
                yield None
            return planned

        with patch(
            "kitt.goals.auto_contract.ContractPlanner.iter_plan",
            side_effect=iter_planned,
        ), patch(
            "kitt.goals.auto_contract.render_contract",
            return_value="contract complete",
        ):
            events = list(iter_automatic_contract(runtime, command))

        self.assertEqual(type(events[0]).__name__, "TurnStarted")
        self.assertEqual(type(events[-1]).__name__, "TurnCompleted")
        self.assertEqual(events[-1].response, "contract complete")
        live_tools = [event for event in events if isinstance(event, ToolStarted)]
        self.assertEqual(len(live_tools), 1)
        self.assertEqual(live_tools[0].tool_name, "repo.read")
        self.assertEqual(runtime.goal_scheduler.scheduled[0], "goal-auto")
        self.assertIn(CAP_MCP_CALL, automatic_contract_capabilities())
        capabilities = runtime.goals.created[0][3]
        self.assertIn(CAP_MCP_CALL, capabilities)
        self.assertNotIn(CAP_NETWORK_ACCESS, capabilities)  # reserved marker owns the default grant

    def test_automatic_network_authority_reaches_scheduler_step_but_not_harness_or_final(self):
        from kitt.core.autonomy_policy import AutonomyPolicy
        from kitt.core.turn_events import TurnBlocked
        captured = []
        def run_turn(command):
            captured.append(command)
            yield TurnBlocked(reason="fixture stops before host execution")
        processor = SimpleNamespace(config=RuntimeConfig(), run_turn=run_turn,
            registry=SimpleNamespace(policy=SimpleNamespace(autonomy=AutonomyPolicy.preset("autonomous"))))
        capabilities = automatic_contract_capabilities(processor, TurnCommand("conv", "Install dependencies"))
        goal = self.goals.create_contract("conv", "Install and validate", [
            _item("T01", check_ids=["python.tests"]),
            _item("FINAL", kind="final", depends_on=["T01"]),
        ], [cap for cap in capabilities if cap != CAP_NETWORK_ACCESS])
        self.assertNotIn(CAP_NETWORK_ACCESS, goal.capabilities)
        with self.db.get_connection() as connection:
            connection.execute("UPDATE goal_contract_items SET attempts=1 WHERE goal_id=?", (goal.id,))
        RuntimeStateStore(self.db, "ws", "conv").set(goal_inputs_key(goal.id), {"autonomous_network": True})
        runtime = SimpleNamespace(database=self.db, workspace_id="ws", goals=self.goals,
            processor=processor, policy=processor.registry.policy,
            registry=SimpleNamespace(process_runner=object()))
        executor = GoalStepExecutor(lambda: runtime)
        with patch("kitt.goals.executor.parallel_contract_result", return_value=None):
            executor(goal, lease_id="lease", lease_owner_id="owner")
            first = captured[-1]
            self.assertIn(CAP_NETWORK_ACCESS, first.security_context.capabilities)
            self.assertTrue(first.security_context.autonomous_network_default)
            self.assertEqual(first.security_context.fencing_token, "lease")
            self.assertEqual(first.security_context.fencing_owner_id, "owner")
            self.assertFalse(first.harness_goal_trial)
            processor.config = replace(processor.config, autonomous_shell_network=False)
            executor(goal, lease_id="lease", lease_owner_id="owner")
            self.assertNotIn(CAP_NETWORK_ACCESS, captured[-1].security_context.capabilities)
            self.assertTrue(captured[-1].harness_goal_trial)
            processor.config = replace(processor.config, autonomous_shell_network=True)
            with self.db.get_connection() as connection:
                connection.execute("UPDATE goal_contract_items SET status='DONE' WHERE goal_id=? AND local_id='T01'", (goal.id,))
            executor(goal, lease_id="lease", lease_owner_id="owner")
            self.assertNotIn(CAP_NETWORK_ACCESS, captured[-1].security_context.capabilities)

    def test_automatic_network_marker_write_failure_cancels_without_scheduling(self):
        from kitt.core.autonomy_policy import AutonomyPolicy
        processor = SimpleNamespace(config=RuntimeConfig(), registry=SimpleNamespace(
            policy=SimpleNamespace(autonomy=AutonomyPolicy.preset("autonomous"))))
        scheduled = []
        runtime = SimpleNamespace(canonical_root=Path(self.tmp.name), database=self.db,
            workspace_id="ws", goals=self.goals, processor=processor,
            goal_scheduler=SimpleNamespace(_running=True, schedule_goal=lambda *a, **kw: scheduled.append(a)))
        planned = [_item("T01"), _item("FINAL", kind="final", depends_on=["T01"])]
        def iter_planned(*args, **kwargs):
            if False:
                yield None
            return planned
        original_set = RuntimeStateStore.set
        def refuse_marker(store, key, value, *args, **kwargs):
            if key.startswith("goal.inputs:"):
                return False
            return original_set(store, key, value, *args, **kwargs)
        with patch("kitt.goals.auto_contract.ContractPlanner.iter_plan", side_effect=iter_planned), \
                patch.object(RuntimeStateStore, "set", refuse_marker):
            results = list(iter_automatic_contract(runtime, TurnCommand("conv", "Install packages")))
        self.assertIsInstance(results[-1], TurnFailed)
        goal = self.goals.latest_contract("conv")
        self.assertEqual(goal.state, "CANCELLED")
        self.assertNotIn(CAP_NETWORK_ACCESS, goal.capabilities)
        self.assertIsNone(RuntimeStateStore(self.db, "ws", "conv").get(goal_inputs_key(goal.id)))
        self.assertEqual(scheduled, [])

    def test_contract_approval_resume_keeps_attempt_count(self):
        goal = self._contract(max_attempts=4)
        with self.db.get_connection() as connection:
            connection.execute(
                "UPDATE goals SET state='WAITING_APPROVAL',lease_id=NULL,"
                "lease_owner_id=NULL,lease_expires_at=NULL WHERE id=?",
                (goal.id,),
            )
            item = self.goals.current_item(goal.id)
            connection.execute(
                "UPDATE goal_contract_items SET status='PENDING',attempts=2 WHERE id=?",
                (item.id,),
            )

        resumed = self.goals.resume_after_approval(
            goal.id,
            conversation_id="conv",
        )

        self.assertIsNotNone(resumed)
        self.assertEqual(resumed.state, "ACTIVE")
        current = self.goals.current_item(goal.id)
        self.assertEqual(current.status, "PENDING")
        self.assertEqual(current.attempts, 2)

    def test_human_approval_wait_does_not_exhaust_execution_wall_budget(self):
        goal = self._contract()
        now = time.time()
        with self.db.get_connection() as connection:
            connection.execute(
                "UPDATE goals SET state='WAITING_APPROVAL',started_at=?,updated_at=?,"
                "max_wall_seconds=60,lease_id=NULL WHERE id=?",
                (now - 3600 - 15, now - 3600, goal.id),
            )
        resumed = self.goals.resume_after_approval(goal.id, conversation_id="conv")
        assert resumed.state == "ACTIVE"
        assert 14 <= time.time() - resumed.started_at < 17
        assert resumed.max_wall_seconds == 60

    def test_denied_contract_approval_blocks_current_item(self):
        goal = self._contract()
        with self.db.get_connection() as connection:
            connection.execute(
                "UPDATE goals SET state='WAITING_APPROVAL',lease_id=NULL,"
                "lease_owner_id=NULL,lease_expires_at=NULL WHERE id=?",
                (goal.id,),
            )

        blocked = self.goals.block_waiting_contract(
            goal.id,
            "denied",
            conversation_id="conv",
        )

        self.assertIsNotNone(blocked)
        self.assertEqual(blocked.status, "BLOCKED")
        self.assertEqual(self.goals.get(goal.id).state, "FAILED")

    def test_no_history_turns_get_isolated_provider_session_keys(self):
        processor = object.__new__(TurnProcessor)
        processor._proxy_session_key = "agent-window:test"
        first = processor._provider_session_key(
            None,
            "conv",
            isolated_turn_id="turn-a",
        )
        second = processor._provider_session_key(
            None,
            "conv",
            isolated_turn_id="turn-b",
        )
        self.assertNotEqual(first, second)
        self.assertIn(":isolated:conv:turn-a", first)

    def test_fresh_schema_and_v11_upgrade_create_contract_table(self):
        self.assertEqual(CURRENT_SCHEMA_VERSION, 12)
        with self.db.get_connection() as connection:
            table = connection.execute(
                """SELECT name FROM sqlite_master
                   WHERE type='table' AND name='goal_contract_items'"""
            ).fetchone()
            self.assertIsNotNone(table)

        connection = sqlite3.connect(":memory:")
        try:
            connection.execute("CREATE TABLE schema_info(version INTEGER PRIMARY KEY)")
            connection.execute("INSERT INTO schema_info(version) VALUES(11)")
            MigrationRunner().migrate(connection)
            version = connection.execute(
                "SELECT version FROM schema_info LIMIT 1"
            ).fetchone()[0]
            table = connection.execute(
                """SELECT name FROM sqlite_master
                   WHERE type='table' AND name='goal_contract_items'"""
            ).fetchone()
            self.assertEqual(version, 12)
            self.assertIsNotNone(table)
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
