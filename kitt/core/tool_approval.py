"""Persist one approval for the concrete tool selected by the host."""
from __future__ import annotations

import hashlib
import sqlite3
import time

from kitt.core.pending_action import PendingAction
from kitt.core.turn_events import ApprovalRequired, TurnBlocked
from kitt.security.authority_snapshot import capture_authority_snapshot
from kitt.security.mutation_preconditions import MutationPrecondition, capture_preconditions


def concrete_approval_action(metadata, tool_name, tool_args):
    action = str(metadata.get("approval_action") or tool_name)
    payload = metadata.get("approval_payload")
    if not isinstance(payload, dict):
        payload = tool_args
    elif (
        tool_name in {"kitt_runtime", "run_command"}
        and action == "project.prepare" and metadata.get("operation") == "project.prepare"
    ):
        return action, payload, "kitt_runtime", {"operation": "project.prepare", "arguments": dict(payload)}
    elif (
        tool_name == "kitt_runtime"
        and tool_args.get("operation") == "repo.edit_symbol"
        and metadata.get("operation") == "repo.edit_symbol"
        and action == "write_file"
    ):
        # Replay the structural operation, not a raw write and not the original
        # unpinned model arguments. Its policy grant binds this exact payload.
        return action, payload, tool_name, {"operation": "repo.edit_symbol", "arguments": dict(payload)}
    resume_tool = str(metadata.get("resume_tool_name") or tool_name)
    resume_args = dict(payload) if metadata.get("resume_tool_name") else dict(tool_args)
    return action, payload, resume_tool, resume_args



def approval_display_arguments(tool_name: str, resume_args: dict, action_hash: str) -> dict:
    """Recover the exact approved payload, not the runtime replay envelope."""
    from kitt.tools.policy_engine import PolicyEngine

    if not isinstance(resume_args, dict):
        return {}
    candidates = (resume_args, resume_args.get("arguments"))
    for candidate in candidates:
        if isinstance(candidate, dict) and PolicyEngine.generate_action_hash(tool_name, candidate) == action_hash:
            return dict(candidate)
    # Do not present an unbound network proposal. Other legacy approvals
    # retain their original preview; the grant still validates the hash.
    return {} if tool_name == "project.prepare" else dict(resume_args)

def _preconditions(root_path, tool_name, args, metadata):
    if tool_name == "kitt_runtime" and args.get("operation") == "repo.edit_symbol":
        payload = args.get("arguments")
        if not isinstance(payload, dict) or not payload.get("path") or not payload.get("expected_file_hash"):
            raise ValueError("Structural approval lacks a checked file precondition")
        return [MutationPrecondition(payload["path"], True, payload["expected_file_hash"])]
    preconditions = capture_preconditions(root_path, tool_name, args)
    if tool_name == "apply_patch" and "before_hashes" in metadata:
        hashes = metadata["before_hashes"]
        if not isinstance(hashes, dict):
            raise ValueError("Invalid patch precondition hashes")
        # Never re-baseline hashes taken before the approval was requested.
        return [
            MutationPrecondition(path, digest is not None, digest)
            for path, digest in hashes.items()
        ]
    return preconditions


def _pending_action(processor, cmd, workspace_id, tool_name, tool_args,
                    tool_result, security_context):
    metadata = tool_result.metadata or {}
    action, payload, resume_tool, resume_args = concrete_approval_action(
        metadata, tool_name, tool_args
    )
    action_hash = processor.registry.policy.generate_action_hash(action, payload)
    approval_id = f"req_{cmd.turn_id}_{hashlib.sha256(action_hash.encode()).hexdigest()[:8]}"
    preconditions = _preconditions(
        processor.root_path, resume_tool, resume_args, metadata
    )
    snapshot = security_context.to_dict()
    snapshot["mutation_preconditions"] = [p.to_dict() for p in preconditions]
    sandbox = getattr(
        getattr(processor.registry, "process_runner", None), "sandbox", None
    )
    snapshot["authority_snapshot"] = capture_authority_snapshot(
        security_context,
        policy=processor.registry.policy,
        autonomy=processor.registry.policy.autonomy,
        approval_manager=processor.registry.approval_manager,
        sandbox_profile=str(getattr(sandbox, "default_profile", "workspace-write")),
    )
    pending = PendingAction(
        id=f"pa_{cmd.turn_id}",
        approval_request_id=approval_id,
        turn_id=cmd.turn_id,
        conversation_id=cmd.conversation_id,
        workspace_id=workspace_id,
        tool_name=resume_tool,
        normalized_args=resume_args,
        action_hash=action_hash,
        source_response_sha256=processor._args_digest(resume_args),
        affected_paths=[p.path for p in preconditions],
        before_hashes={p.path: p.expected_sha256 for p in preconditions},
        created_at=time.time(),
        expires_at=0.0,
        state="pending",
        security_context=snapshot,
    )
    return pending, action, payload


def hold_pending_cache(processor, turn_id, conversation_id):
    """Pin the conversation's local prompt cache while approval waits.

    F6 wiring of the F2 client hold/release: while a human decision is
    pending, another conversation must not evict this one's KV slot.
    Idempotent per turn (the processor tracks held turns, so a double
    hold or an unpaired release can never unbalance the client's
    refcount) and fail-safe: cache pinning never breaks approval.
    """
    try:
        held = getattr(processor, "_cache_held_turns", None)
        if held is None:
            held = processor._cache_held_turns = {}
        if turn_id in held:
            return
        client = (getattr(processor, "execution_client", None)
                  or getattr(processor, "_last_execution_client", None))
        hold = getattr(client, "hold_conversation_cache", None)
        if callable(hold) and hold(conversation_id):
            held[turn_id] = conversation_id
    except Exception:
        pass


def release_pending_cache(processor, turn_id):
    """Release a hold taken by ``hold_pending_cache`` (paired, once)."""
    try:
        held = getattr(processor, "_cache_held_turns", None) or {}
        conversation_id = held.pop(turn_id, None)
        if conversation_id is None:
            return
        client = (getattr(processor, "execution_client", None)
                  or getattr(processor, "_last_execution_client", None))
        release = getattr(client, "release_conversation_cache", None)
        if callable(release):
            release(conversation_id)
    except Exception:
        pass


def _retire_cancelled(processor, pending, history):
    release_pending_cache(processor, pending.turn_id)
    processor.pending_actions.pop(pending.turn_id, None)
    if history is not None:
        try:
            history.repo.cancel_pending_action(pending.id)
        except Exception:
            pass
    processor.registry.approval_manager.deny(
        pending.approval_request_id, "Turn cancelled before approval"
    )


def require_tool_approval(processor, cmd, workspace_id, tool_name, tool_args,
                          tool_result, security_context):
    """Return an approval event, a typed block, or None after cancellation."""
    if not processor.turn_guard.begin(cmd.turn_id):
        return None
    pending = None
    history = processor.history_service
    saved = False
    try:
        pending, action, payload = _pending_action(
            processor, cmd, workspace_id, tool_name, tool_args,
            tool_result, security_context,
        )
        if history is not None:
            history.repo.save_pending_action(pending)
            saved = True
        processor.registry.approval_manager.register_request(
            cmd.turn_id, cmd.conversation_id, workspace_id,
            pending.action_hash, pending.approval_request_id, tool_name=action,
        )
        processor.pending_actions[cmd.turn_id] = pending
        hold_pending_cache(processor, cmd.turn_id, cmd.conversation_id)
    except (ValueError, sqlite3.IntegrityError) as exc:
        if saved:
            history.repo.cancel_pending_action(pending.id)
        return TurnBlocked(reason=f"Approval registration rejected: {exc}")
    finally:
        processor.turn_guard.end(cmd.turn_id)

    if processor._cancel_requested(cmd.turn_id):
        _retire_cancelled(processor, pending, history)
        return None
    return ApprovalRequired(
        turn_id=cmd.turn_id,
        conversation_id=cmd.conversation_id,
        tool_name=action,
        args=payload,
        action_hash=pending.action_hash,
        approval_request_id=pending.approval_request_id,
        workspace_id=workspace_id,
        executable_identity=(
            f"{security_context.principal_type}:{security_context.principal_id}"
        ),
    )
