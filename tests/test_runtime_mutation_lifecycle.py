from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import patch

import pytest

from kitt.composition.runtime import KittRuntime
from kitt.core.runtime_config import RuntimeConfig
from kitt.security.capabilities import CAP_REPO_READ, CAP_REPO_WRITE
from kitt.security.context import ExecutionSecurityContext
from kitt.validation.orchestrator import VerificationReport


@pytest.fixture
def workspace(tmp_path):
    runtime = KittRuntime.build(
        str(tmp_path), RuntimeConfig(history_enabled=True, persistence_enabled=True),
    )
    try:
        runtime.policy.autonomy = runtime.autonomy_store.set_preset("allow-all")
        conv = runtime.history.new_conversation("one mutation lifecycle")["id"]
        security = ExecutionSecurityContext.create_user_context(
            workspace_id=runtime.workspace_id, conversation_id=conv, turn_id="once",
            capabilities={CAP_REPO_READ, CAP_REPO_WRITE},
        )
        yield runtime, security
    finally:
        runtime.close()


def _call(runtime, security, name, args, **kwargs):
    return runtime.registry.execute_tool(
        name, args, turn_id=security.turn_id, conversation_id=security.conversation_id,
        workspace_id=security.workspace_id, security_context=security, **kwargs,
    )


@pytest.mark.parametrize(("name", "operation"), [
    ("write_file", "repo.write_file"),
    ("apply_patch", "patch.apply"),
    ("create_directory", "repo.create_directory"),
])
@pytest.mark.parametrize("wire", ["direct", "composite", "composite-json"])
@pytest.mark.parametrize("passed", [True, False])
def test_file_mutations_verify_snapshot_and_roll_back_exactly_once(
    workspace, tmp_path, name, operation, wire, passed,
):
    runtime, security = workspace
    is_directory = name == "create_directory"
    target = tmp_path / ("new" if is_directory else "sample.txt")
    if not is_directory:
        target.write_bytes(b"before\n")
    args = {
        "write_file": {"path": target.name, "content": "after\n"},
        "create_directory": {"path": target.name},
        "apply_patch": {
            "patch": "sample.txt\n<<<<<<< SEARCH\nbefore\n=======\nafter\n>>>>>>> REPLACE\n",
        },
    }[name]
    call_name, call_args = (name, args) if wire == "direct" else (
        "kitt_runtime",
        {"operation": operation, "arguments": json.dumps(args) if wire == "composite-json" else args},
    )
    snapshots = runtime.processor.workspace_snapshot_service
    coordinator = runtime.processor.run_coordinator
    verifier = runtime.registry._agent_verifier

    def verify(paths, **_kwargs):
        assert paths == [target.name]
        if is_directory:
            assert target.is_dir()
        else:
            assert target.read_bytes() == b"after\n"
        return VerificationReport(ok=passed, checked_paths=paths)

    with (
        patch.object(coordinator, "claim_tool", wraps=coordinator.claim_tool) as claim,
        patch.object(coordinator, "release_tool", wraps=coordinator.release_tool) as release,
        patch.object(snapshots, "capture", wraps=snapshots.capture) as capture,
        patch.object(snapshots, "restore", wraps=snapshots.restore) as restore,
        patch.object(verifier, "verify", side_effect=verify) as live_gate,
    ):
        result = _call(runtime, security, call_name, call_args)

    assert result.success == passed, result.error
    claim.assert_called_once()
    release.assert_called_once()
    capture.assert_called_once()
    live_gate.assert_called_once()
    assert result.metadata["workspace_snapshot_id"] == snapshots._last_by_turn[security.turn_id]
    assert result.metadata["verification"]["ok"] == passed
    if passed:
        restore.assert_not_called()
    else:
        restore.assert_called_once()
        assert result.metadata["post_edit_rolled_back"] is True
        assert result.metadata["rollback_paths"] == [target.name]
    if is_directory:
        assert target.is_dir() == passed
    else:
        assert target.read_bytes() == (b"after\n" if passed else b"before\n")


def test_runtime_broker_preserves_approval_and_path_scope(workspace, tmp_path):
    runtime, security = workspace
    path = tmp_path / "sample.txt"
    path.write_bytes(b"before\n")
    args = {"operation": "repo.write_file", "arguments": {"path": path.name, "content": "after\n"}}
    verifier = runtime.registry._agent_verifier

    with patch.object(verifier, "verify", wraps=verifier.verify) as live_gate:
        denied = _call(
            runtime, replace(security, path_scope=frozenset({"elsewhere"})),
            "kitt_runtime", args,
        )
        assert not denied.success and "scope" in denied.error
        assert path.read_bytes() == b"before\n"
        live_gate.assert_not_called()

        runtime.policy.autonomy = runtime.autonomy_store.set_preset("supervised")
        pending = _call(runtime, security, "kitt_runtime", args)
        assert pending.requires_approval and pending.metadata["resume_tool_name"] == "write_file"
        assert path.read_bytes() == b"before\n"
        live_gate.assert_not_called()
        effective = pending.metadata["approval_payload"]
        action = runtime.policy.generate_action_hash("write_file", effective)
        scope = (security.turn_id, security.conversation_id, security.workspace_id)
        runtime.approval.register_request(*scope, action, "exact", tool_name="write_file")
        grant = runtime.approval.issue_grant(*scope, action, approval_id="exact")
        assert grant is not None

        result = _call(
            runtime, security, "kitt_runtime", args, grant=grant, expected_approval_id="exact",
        )
        assert result.success, result.error
        assert path.read_bytes() == b"after\n"
        assert runtime.approval.is_nonce_used(grant.nonce)
        live_gate.assert_called_once()


def test_unrelated_nested_mutation_keeps_its_own_post_edit_gate(workspace, tmp_path):
    runtime, security = workspace
    path = tmp_path / "sample.txt"
    path.write_bytes(b"before\n")
    verifier = runtime.registry._agent_verifier

    # A plan-like host callback may legitimately initiate an independent
    # concrete write; recursion alone must never elide that write's gate.
    def nested(*_args):
        return {"wrote": _call(runtime, security, "write_file", {
            "path": path.name, "content": "after\n",
        }).success}

    with (
        patch.object(runtime.processor.task_plans, "inspect", side_effect=nested),
        patch.object(verifier, "verify", wraps=verifier.verify) as live_gate,
    ):
        result = _call(runtime, security, "kitt_runtime", {"operation": "plan.inspect", "arguments": {}})

    assert result.success, result.error
    assert json.loads(result.output) == {"wrote": True}
    assert path.read_bytes() == b"after\n"
    live_gate.assert_called_once()
