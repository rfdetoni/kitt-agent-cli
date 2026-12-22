from __future__ import annotations

import json
import io
import time
from dataclasses import replace
from unittest.mock import patch

import pytest

from kitt.core.autonomy_policy import AutonomyPolicy
from kitt.core.execution_request import ExecutionRequest
from kitt.composition.runtime import KittRuntime
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_events import ApprovalRequired, TurnCompleted, TurnFailed
from kitt.domain.entities import ModelProfile
from kitt.goals.auto_contract import resolve_goal_approval
from kitt.security.capabilities import CAP_PROCESS_RUN, CAP_REPO_WRITE
from kitt.security.context import ExecutionSecurityContext
from kitt.interface.tui.fallback import PlainLineUI
from kitt.tools.process_runner import ProcessResult


@pytest.fixture
def model_goal(tmp_path):
    runtime = KittRuntime.build(
        str(tmp_path), RuntimeConfig(history_enabled=True, persistence_enabled=True)
    )
    try:
        # Approval roundtrips explicitly run under ASK; other tests select
        # autonomous mode themselves.
        runtime.policy.autonomy = runtime.autonomy_store.set_preset("supervised")
        conversation_id = runtime.history.new_conversation("model approval flow")["id"]
        items = [
            dict(
                local_id=local_id,
                kind=kind,
                title=local_id,
                prompt="inspect",
                validation_prompt="verify",
                success_criteria=["verified"],
                check_ids=[],
                paths=[],
                depends_on=dependencies,
            )
            for local_id, kind, dependencies in [("T01", "task", []), ("FINAL", "final", ["T01"])]
        ]
        goal = runtime.goals.create_contract(
            conversation_id, "approval flow", items, [CAP_PROCESS_RUN], None, 1800, 5
        )
        security = ExecutionSecurityContext(
            workspace_id=runtime.workspace_id,
            conversation_id=conversation_id,
            turn_id="model-turn",
            origin="SCHEDULE",
            principal_type="GOAL",
            principal_id=goal.id,
            capabilities=frozenset({CAP_PROCESS_RUN}),
            trace_id="approval-flow",
            fencing_token="lease",
            fencing_owner_id="scheduler",
            fencing_subject_type="GOAL",
            fencing_subject_id=goal.id,
        )
        with runtime.database.get_connection() as connection:
            connection.execute(
                "INSERT INTO turns(id,conversation_id,ordinal,state,mode,started_at) "
                "VALUES(?,?,1,'RUNNING','auto',?)",
                (security.turn_id, conversation_id, time.time()),
            )
            connection.execute(
                "UPDATE goals SET state='RUNNING',lease_id='lease',lease_owner_id='scheduler',"
                "lease_expires_at=? WHERE id=?",
                (time.time() + 300, goal.id),
            )
        yield runtime, goal, security
    finally:
        runtime.close()


def model_process_call(runtime, security, args, operation="process.run"):
    responses = iter(
        [
            json.dumps(
                {
                    "action": "use_tool",
                    "tool": "kitt_runtime",
                    "tool_input": {"operation": operation, "arguments": args},
                    "content": None,
                    "reasoning_summary": "Run the workspace check.",
                    "loop": None,
                }
            ),
            json.dumps(
                {
                    "action": "final_response",
                    "tool": None,
                    "tool_input": None,
                    "content": "done",
                    "reasoning_summary": "Check complete.",
                    "loop": None,
                }
            ),
        ]
    )

    def stream(*_args, **_kwargs):
        yield next(responses), None

    command = TurnCommand(
        conversation_id=security.conversation_id,
        prompt="inspect workspace",
        mode="auto",
        turn_id=security.turn_id,
        security_context=security,
    )
    request = ExecutionRequest(
        system_prompt="Use the host tool.",
        messages=[{"role": "user", "content": command.prompt}],
        enabled_tools=["kitt_runtime"],
        agent_route="agent-loop",
    )
    with patch.object(runtime.processor, "_stream_execution_response", side_effect=stream):
        return [
            event
            for event, _, _ in runtime.processor._execute_tool_loop_core(
                command,
                request,
                ModelProfile(backend="openai", model="fixture"),
                None,
                runtime.workspace_id,
                security,
            )
        ]


def command_args():
    # Keep the actual executable spelling from the user log. sys.executable
    # resolves to python3.14 and missed the python3 -c policy branch before.
    return {
        "argv": [
            "python3",
            "-c",
            "with open('executed.txt','a') as output:\n    output.write('once\\n')",
        ],
        "timeout_seconds": 20,
        "network": False,
    }


def _install_workspace_worker(runtime, root, monkeypatch):
    def run(argv, *, sandbox_profile, require_strong_sandbox, **_kwargs):
        assert argv == command_args()["argv"]
        assert sandbox_profile == "workspace-write" and require_strong_sandbox
        with (root / "executed.txt").open("a", encoding="utf-8") as target:
            target.write("once\n")
        return ProcessResult(argv, 0, "", "", 1, sandbox_profile=sandbox_profile, sandbox_strong=True)

    monkeypatch.setattr(runtime.registry.process_runner, "run", run)


def test_allow_all_model_process_does_not_request_approval(model_goal, tmp_path):
    runtime, _, security = model_goal
    runtime.policy.autonomy = AutonomyPolicy.preset("allow-all")
    events = model_process_call(runtime, security, command_args())
    assert not any(isinstance(event, (ApprovalRequired, TurnFailed)) for event in events), events
    # Automatic host commands must not run unconfined on CI runners lacking
    # bubblewrap. The test's concern is absence of recurrent approvals.
    if runtime.registry.process_runner.sandbox.is_strong_available("workspace-write"):
        assert (tmp_path / "executed.txt").read_text() == "once\n"
    else:
        assert not (tmp_path / "executed.txt").exists()


@pytest.mark.parametrize("changed_while_waiting", [False, True])
def test_composite_patch_preserves_approval_preconditions(
    model_goal, tmp_path, changed_while_waiting
):
    runtime, _, security = model_goal
    security = replace(security, capabilities=security.capabilities | {CAP_REPO_WRITE})
    path = tmp_path / "sample.txt"
    path.write_text("before\n")
    args = {"patch": "sample.txt\n<<<<<<< SEARCH\nbefore\n=======\nafter\n>>>>>>> REPLACE\n"}
    events = model_process_call(runtime, security, args, "patch.apply")
    approval = next(event for event in events if isinstance(event, ApprovalRequired))
    action = runtime.history.repo.get_valid_pending_action(
        f"pa_{security.turn_id}", security.workspace_id
    )
    assert action.tool_name == "apply_patch"
    assert action.affected_paths == ["sample.txt"]
    if changed_while_waiting:
        path.write_text("changed\n")
    grant = runtime.approval.issue_grant(
        security.turn_id,
        security.conversation_id,
        security.workspace_id,
        action.action_hash,
        approval_id=approval.approval_request_id,
    )
    results = list(runtime.processor.continue_turn(security.turn_id, grant))
    assert any(isinstance(event, TurnFailed) for event in results) == changed_while_waiting, results
    assert path.read_text() == ("changed\n" if changed_while_waiting else "after\n")


@pytest.mark.parametrize("changed_while_waiting", [False, True])
def test_structural_edit_resumes_approved_symbol_in_fenced_goal(model_goal, tmp_path, changed_while_waiting):
    runtime, goal, security = model_goal
    security = replace(security, capabilities=security.capabilities | {CAP_REPO_WRITE})
    path = tmp_path / "sample.py"
    original = "def sample():\n    return 1\n"
    path.write_text(original)
    args = {
        "symbol_id": "sample.py::sample", "action": "replace_text",
        "search": "return 1", "replacement": "return 2",
    }
    events = model_process_call(runtime, security, args, "repo.edit_symbol")
    approval = next(event for event in events if isinstance(event, ApprovalRequired))
    action = runtime.history.repo.get_valid_pending_action(f"pa_{security.turn_id}", security.workspace_id)
    assert action.tool_name == "kitt_runtime"
    assert action.affected_paths == ["sample.py"]
    assert action.normalized_args == {"operation": "repo.edit_symbol", "arguments": approval.args}
    assert action.before_hashes == {"sample.py": approval.args["expected_file_hash"]}
    assert approval.tool_name == "write_file"
    if changed_while_waiting:
        path.write_text(original + "\n# external edit\n")
    with runtime.database.get_connection() as connection:
        connection.execute(
            "UPDATE goals SET state='WAITING_APPROVAL',lease_id=NULL,lease_owner_id=NULL,"
            "lease_expires_at=NULL WHERE id=?",
            (goal.id,),
        )
    grant = runtime.approval.issue_grant(
        security.turn_id, security.conversation_id, security.workspace_id,
        action.action_hash, approval_id=approval.approval_request_id,
    )
    resolution = resolve_goal_approval(runtime, grant)
    assert resolution.success != changed_while_waiting, resolution.error
    expected = original + "\n# external edit\n" if changed_while_waiting else original.replace("1", "2")
    assert path.read_text() == expected
    assert runtime.approval.is_nonce_used(grant.nonce) != changed_while_waiting


@pytest.mark.parametrize("remember_scope", [None, "session", "workspace"])
def test_model_pending_action_resumes_same_fenced_goal(model_goal, tmp_path, remember_scope, monkeypatch):
    runtime, goal, security = model_goal
    _install_workspace_worker(runtime, tmp_path, monkeypatch)
    runtime.policy.autonomy = AutonomyPolicy.preset("supervised")
    args = command_args()
    events = model_process_call(runtime, security, args)
    approval = next(event for event in events if isinstance(event, ApprovalRequired))
    action = runtime.history.repo.get_valid_pending_action(
        f"pa_{security.turn_id}", security.workspace_id
    )
    assert action.tool_name == "run_command"
    assert action.normalized_args == args
    assert action.action_hash == runtime.policy.generate_action_hash(action.tool_name, args)
    assert not (tmp_path / "executed.txt").exists()
    with runtime.database.get_connection() as connection:
        connection.execute(
            "UPDATE goals SET state='WAITING_APPROVAL',lease_id=NULL,lease_owner_id=NULL,"
            "lease_expires_at=NULL WHERE id=?",
            (goal.id,),
        )
    if remember_scope:
        runtime.approval.remember(
            "run_command",
            "**",
            "allow",
            remember_scope,
            conversation_id=security.conversation_id if remember_scope == "session" else None,
            workspace_id=security.workspace_id,
            executable_identity=f"GOAL:{goal.id}",
        )
    grant = runtime.approval.issue_grant(
        security.turn_id,
        security.conversation_id,
        security.workspace_id,
        action.action_hash,
        approval_id=approval.approval_request_id,
    )
    resolution = resolve_goal_approval(runtime, grant)
    assert resolution.success, resolution.error
    assert (tmp_path / "executed.txt").read_text() == "once\n"
    assert runtime.goals.get(goal.id).state == "ACTIVE"
    assert runtime.approval.is_nonce_used(grant.nonce)
    assert runtime.history.repo.get_valid_pending_action(action.id, action.workspace_id) is None
    assert not resolve_goal_approval(runtime, grant).success
    assert (tmp_path / "executed.txt").read_text() == "once\n"


@pytest.mark.asyncio
async def test_plain_ui_resumes_contract_through_its_owner(model_goal, tmp_path, monkeypatch):
    runtime, goal, security = model_goal
    _install_workspace_worker(runtime, tmp_path, monkeypatch)
    runtime.config = replace(runtime.config, daemon_enabled=False)
    events = model_process_call(runtime, security, command_args())
    approval = next(event for event in events if isinstance(event, ApprovalRequired))
    with runtime.database.get_connection() as connection:
        connection.execute(
            "UPDATE goals SET state='WAITING_APPROVAL',lease_id=NULL,lease_owner_id=NULL,"
            "lease_expires_at=NULL WHERE id=?",
            (goal.id,),
        )

    def observe(*_args):
        yield approval
        yield TurnCompleted(response="contract resumed")

    output = io.StringIO()
    ui = PlainLineUI(runtime, input_stream=io.StringIO("y\n"), output_stream=output)
    with (
        patch("kitt.goals.auto_contract.iter_automatic_contract", side_effect=observe),
        patch.object(
            runtime.history, "get_or_create_active", return_value={"id": security.conversation_id}
        ),
    ):
        await ui.run_turn("inspect workspace")
    assert runtime.goals.get(goal.id).state == "ACTIVE"
    assert "contract resumed" in output.getvalue()
    assert "Error:" not in output.getvalue()
    assert (tmp_path / "executed.txt").read_text() == "once\n"


def test_cancel_can_reach_approved_inner_turn_after_popup_closed(model_goal, monkeypatch):
    from kitt.core.turn_events import TurnCancelled
    from kitt.goals.auto_contract import cancel_automatic_contract, goal_active_turn_key
    from kitt.runtime.state import RuntimeStateStore

    runtime, goal, security = model_goal
    events = model_process_call(runtime, security, command_args())
    approval = next(event for event in events if isinstance(event, ApprovalRequired))
    with runtime.database.get_connection() as connection:
        connection.execute(
            "UPDATE goals SET state='WAITING_APPROVAL',lease_id=NULL,lease_owner_id=NULL,"
            "lease_expires_at=NULL WHERE id=?", (goal.id,),
        )
    grant = runtime.approval.issue_grant(
        security.turn_id, security.conversation_id, security.workspace_id,
        approval.action_hash, approval_id=approval.approval_request_id,
    )
    state = RuntimeStateStore(runtime.database, runtime.workspace_id, security.conversation_id)
    state.set("auto-contract:outer", {"goal_id": goal.id})

    def cancel_while_executing(turn_id, _grant):
        assert state.get(goal_active_turn_key(goal.id)) == {"turn_id": turn_id}
        assert cancel_automatic_contract(runtime, security.conversation_id, "outer", "user cancelled")
        assert runtime.processor.cancellation_registry.is_cancelled(turn_id)
        yield TurnCancelled(reason="user cancelled")

    monkeypatch.setattr(runtime.processor, "continue_turn", cancel_while_executing)
    result = resolve_goal_approval(runtime, grant)
    assert not result.success
    assert state.get(goal_active_turn_key(goal.id)) is None
    assert runtime.goals.get(goal.id).state == "CANCELLED"


@pytest.mark.parametrize("offline_result", ["test_failure", "same_dependency", "cancelled", "download_failure"])
def test_approved_preparation_resumes_only_real_code_failure(model_goal, tmp_path, monkeypatch, offline_result):
    from kitt.goals.auto_contract import goal_resume_key
    from kitt.goals.contract_execution import build_contract_prompt, prepare_contract_step
    from kitt.runtime.state import RuntimeStateStore

    runtime, goal, security = model_goal
    runtime.policy.autonomy = runtime.autonomy_store.set_preset("allow-all")
    security = replace(security, capabilities=security.capabilities | {CAP_REPO_WRITE})
    (tmp_path / "pom.xml").write_text("<project><modelVersion>4.0.0</modelVersion></project>")
    calls = []
    missing = "[ERROR] Could not resolve dependencies: x:y:jar:1 not downloaded in offline mode"
    monkeypatch.setattr(runtime.registry.process_runner.sandbox, "is_strong_available", lambda _p: True)

    def worker(argv, **options):
        calls.append(tuple(argv))
        online = options["sandbox_profile"] == "workspace-write+network"
        if online:
            rc, output = (1, "download failed") if offline_result == "download_failure" else (0, "")
        elif len(calls) == 1 or offline_result == "same_dependency":
            rc, output = 1, missing
        else:
            rc, output = 1, "[ERROR] Tests run: 14, Failures: 5"
        return ProcessResult(list(argv), rc, "", output, 1,
            cancelled=(len(calls) == 3 and offline_result == "cancelled"),
            sandbox_profile=options["sandbox_profile"], sandbox_backend="bubblewrap",
            sandbox_strong=True, sandbox_network_isolated=not online)

    monkeypatch.setattr(runtime.registry.process_runner, "run", worker)
    raw = {"argv": ["sh", "-c", "which mvn && mvn test -Dtest=CnpjValidatorTest "
                    "-Dsurefire.useFile=false 2>&1 | tail -40"], "shell_session": True}
    approval = next(e for e in model_process_call(runtime, security, raw) if isinstance(e, ApprovalRequired))
    assert approval.tool_name == "project.prepare"
    with runtime.database.get_connection() as connection:
        connection.execute("UPDATE goals SET state='WAITING_APPROVAL',lease_id=NULL,lease_owner_id=NULL,"
                           "lease_expires_at=NULL WHERE id=?", (goal.id,))
    grant = runtime.approval.issue_grant(
        security.turn_id, security.conversation_id, security.workspace_id,
        approval.action_hash, approval_id=approval.approval_request_id,
    )
    result = resolve_goal_approval(runtime, grant)
    state = RuntimeStateStore(runtime.database, runtime.workspace_id, security.conversation_id)
    resume = state.get(goal_resume_key(goal.id))
    if offline_result == "test_failure":
        assert result.success, result.error
        assert runtime.goals.get(goal.id).state == "ACTIVE"
        assert resume["validation_failed"] is True and "Failures: 5" in resume["tool_output"]
        current = runtime.goals.get(goal.id)
        prompt = build_contract_prompt(runtime, current, prepare_contract_step(runtime, current, state), resume)
        assert "offline validation failed" in prompt and "Failures: 5" in prompt
        assert "already succeeded" not in prompt
    else:
        assert not result.success
        assert resume is None
        assert runtime.goals.get(goal.id).state == "FAILED"
    assert runtime.approval.is_nonce_used(grant.nonce)
    assert len(calls) == (2 if offline_result == "download_failure" else 3)


@pytest.mark.asyncio
async def test_automatic_contract_popup_preparation_resumes_while_observer_runs(model_goal, tmp_path, monkeypatch):
    """Reproduce the installed TUI path, including real persisted GOAL approval."""
    import asyncio
    import threading
    from types import SimpleNamespace
    from kitt.goals.auto_contract import _approval_event, goal_resume_key
    from kitt.interface.tui.components.permission_card import PermissionCardComponent
    from kitt.interface.tui.event_bridge import TurnEventBridge
    from kitt.interface.tui.reducer import reduce_ui_event
    from kitt.interface.tui.runtime_actions import resolve_approval
    from kitt.interface.tui.state import UIState
    from kitt.runtime.state import RuntimeStateStore

    runtime, goal, security = model_goal
    runtime.config = replace(runtime.config, daemon_enabled=False)
    runtime.policy.autonomy = runtime.autonomy_store.set_preset("allow-all")
    security = replace(security, capabilities=security.capabilities | {CAP_REPO_WRITE})
    (tmp_path / "pom.xml").write_text("<project><modelVersion>4.0.0</modelVersion></project>")
    monkeypatch.setattr(runtime.registry.process_runner.sandbox, "is_strong_available", lambda _p: True)
    calls = []
    online_started, release_online, stop_observer = threading.Event(), threading.Event(), threading.Event()

    def worker(argv, **options):
        calls.append((tuple(argv), options["sandbox_profile"]))
        online = options["sandbox_profile"] == "workspace-write+network"
        if online:
            online_started.set()
            assert release_online.wait(5)
        missing = "[FATAL] Non-resolvable parent POM: x:y:pom:1 not downloaded in offline mode"
        return ProcessResult(
            list(argv), 1 if len(calls) == 1 else 0, "", missing if len(calls) == 1 else "", 1,
            sandbox_profile=options["sandbox_profile"], sandbox_backend="bubblewrap",
            sandbox_strong=True, sandbox_network_isolated=not online,
        )

    monkeypatch.setattr(runtime.registry.process_runner, "run", worker)
    raw = {"argv": ["sh", "-c", "./mvnw test -q 2>&1 | tail -20"], "shell_session": True}
    inner = next(e for e in model_process_call(runtime, security, raw) if isinstance(e, ApprovalRequired))
    with runtime.database.get_connection() as connection:
        connection.execute("UPDATE goals SET state='WAITING_APPROVAL',lease_id=NULL,lease_owner_id=NULL,"
                           "lease_expires_at=NULL WHERE id=?", (goal.id,))

    outer = _approval_event(runtime, goal.id, security.conversation_id)
    assert (outer.tool_name, outer.args, outer.action_hash) == (inner.tool_name, inner.args, inner.action_hash)
    state = UIState(active_overlay="permission")
    def observe(*_args):
        yield outer
        # The single foreground worker is occupied until approved work returns.
        while not stop_observer.wait(0.01):
            if runtime.goals.get(goal.id).state != "WAITING_APPROVAL":
                yield TurnCompleted(response="resumed")
                return

    def close_overlay(**_kwargs):
        state.active_overlay = None

    bridge = TurnEventBridge(runtime, lambda event: reduce_ui_event(state, event), lambda: None)
    ui = SimpleNamespace(state=state, runtime=runtime, bridge=bridge, application=None,
                         close_overlay=close_overlay)
    task = None
    try:
        with patch("kitt.goals.auto_contract.iter_automatic_contract", side_effect=observe):
            await bridge.start("run tests", security.conversation_id)
            for _ in range(100):
                if state.pending_approval:
                    break
                await asyncio.sleep(0.01)
            assert state.pending_approval
            assert PermissionCardComponent.action_for_key(state.pending_approval, "G") is None
            await resolve_approval(ui, "allow_all")
            assert state.pending_approval and len(calls) == 1
            assert PermissionCardComponent.action_for_key(state.pending_approval, "A") == "once"
            task = asyncio.create_task(resolve_approval(ui, "once"))
            assert await asyncio.to_thread(online_started.wait, 2), "approval queued behind observer"
            assert state.pending_approval is None and state.active_overlay is None
            assert not bridge._producer_future.done()
            release_online.set()
            await asyncio.wait_for(task, 3)
            await asyncio.wait_for(bridge._consumer, 3)
        assert [profile for _, profile in calls] == ["workspace-write", "workspace-write+network", "workspace-write"]
        assert calls[0][0] == calls[2][0]
        assert runtime.goals.get(goal.id).state == "ACTIVE"
        receipt = RuntimeStateStore(runtime.database, runtime.workspace_id, security.conversation_id).get(goal_resume_key(goal.id))
        assert receipt is not None and receipt["validation_failed"] is False
    finally:
        stop_observer.set()
        release_online.set()
        if task is not None and not task.done():
            await asyncio.wait_for(task, 6)
        await bridge.shutdown()
