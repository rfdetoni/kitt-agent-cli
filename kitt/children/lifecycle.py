from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict
from functools import wraps
import math
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional

from kitt.artifacts.store import ArtifactStore
from kitt.children.context import narrow_child_paths
from kitt.children.messaging import ChildMessage, ChildMessageRepository
from kitt.children.repository import ChildRepository
from kitt.security.capabilities import (
    DEFAULT_CHILD_CAPABILITIES,
    compute_child_privileges,
)
from kitt.security.context import ExecutionSecurityContext


TERMINAL_CHILD_STATES = {"COMPLETED", "FAILED", "TIMED_OUT", "CANCELLED"}
REUSABLE_CHILD_STATES = {"RETAINED", "COMPLETED", "IDLE", "PASSIVATED"}


def _serialized(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._execution_lock:
            return method(self, *args, **kwargs)
    return wrapped


class ChildAgentManager:
    """Manage isolated retained agents, lifecycle, scope and correlated messaging."""

    LEASE_RENEW_INTERVAL_SECONDS = 20.0

    def __init__(
        self,
        root_dir: str,
        repository: ChildRepository,
        artifacts: ArtifactStore,
        max_children=2,
        max_depth=1,
        workspace_id=None,
        max_worker_seconds=120.0,
        event_callback=None,
        messaging_repo=None,
        allow_peer_agent_messages=False,
        enabled=True,
        state_root_dir: Optional[str] = None,
        budget_allocator=None,
        budget_settler=None,
    ):
        self.root = Path(root_dir).resolve()
        self.state_root = Path(state_root_dir).resolve() if state_root_dir else self.root
        self.repo = repository
        self.artifacts = artifacts
        self.max_children = max_children
        self.max_depth = max_depth
        self.workspace_id = workspace_id or ""
        self.max_worker_seconds = float(max_worker_seconds)
        self._on_event = event_callback or (lambda *_: None)
        # Zero is a valid concurrency limit for mobile/disabled runtimes.
        # ThreadPoolExecutor requires a positive capacity but starts threads
        # only on submission; preserve the actual admission limit of zero.
        self._pool = ThreadPoolExecutor(
            max_workers=max(1, max_children), thread_name_prefix="kitt-child"
        )
        self.messaging = messaging_repo or ChildMessageRepository(repository.db)
        self.allow_peer_agent_messages = allow_peer_agent_messages
        self.enabled = bool(enabled and max_children > 0)
        self._execution_lock = threading.RLock()
        self._processes: dict[str, subprocess.Popen] = {}
        self._lease_keepers: dict[str, tuple[threading.Event, threading.Thread]] = {}
        self._closed = False
        self.coordinator = None
        self._budget_allocator = budget_allocator
        self._budget_settler = budget_settler

    def attach_budget_controller(self, allocator=None, settler=None) -> None:
        self._budget_allocator = allocator
        self._budget_settler = settler

    def _settle_child_budget(
        self,
        child_id: str,
        tokens_used: int = 0,
        calls_used: int = 0,
        cost_used: float = 0.0,
        tools_used: int = 0,
    ) -> None:
        if self._budget_settler is None:
            return
        try:
            self._budget_settler(
                child_id,
                max(0, int(tokens_used)),
                max(0, int(calls_used)),
                max(0.0, float(cost_used)),
                max(0, int(tools_used)),
            )
            child = self.repo.get(child_id)
            if child is not None:
                lease = dict(child.budget_lease or {})
                lease["settled"] = True
                self.repo.update(
                    child_id,
                    budget_lease_json=json.dumps(lease, ensure_ascii=False),
                )
        except Exception:
            logging.getLogger(__name__).exception("Child budget settlement failed for %s", child_id)
            # The child-side lease already enforces the hard cap. Settlement is
            # accounting/release and must not corrupt a completed workspace merge.
            return

    def _accumulate_budget_usage(
        self,
        child_id: str,
        result: dict,
    ) -> dict[str, float | int]:
        child = self.repo.get(child_id)
        if child is None:
            return {"tokens": 0, "calls": 0, "cost": 0.0, "tools": 0}
        lease = dict(child.budget_lease or {})
        consumed = (
            dict(lease.get("consumed") or {})
            if isinstance(lease.get("consumed"), dict)
            else {}
        )
        consumed["tokens"] = max(0, int(consumed.get("tokens", 0) or 0)) + max(
            0, int(result.get("tokens_used", 0) or 0)
        )
        consumed["calls"] = max(0, int(consumed.get("calls", 0) or 0)) + max(
            0, int(result.get("calls_used", 0) or 0)
        )
        consumed["cost"] = max(
            0.0, float(consumed.get("cost", 0.0) or 0.0)
        ) + max(0.0, float(result.get("cost_used", 0.0) or 0.0))
        consumed["tools"] = max(0, int(consumed.get("tools", 0) or 0)) + max(
            0, int(result.get("tools_used", 0) or 0)
        )
        lease["consumed"] = consumed
        self.repo.update(
            child_id,
            budget_lease_json=json.dumps(lease, ensure_ascii=False),
        )
        return consumed

    def _budget_is_settled(self, child_id: str) -> bool:
        child = self.repo.get(child_id)
        return bool(
            child is not None
            and isinstance(child.budget_lease, dict)
            and child.budget_lease.get("settled")
        )

    def _exhaust_budget_usage(self, child_id: str) -> dict[str, float | int]:
        child = self.repo.get(child_id)
        if child is None:
            return {"tokens": 0, "calls": 0, "cost": 0.0, "tools": 0}
        lease = dict(child.budget_lease or {})
        reserved = (
            dict(lease.get("reserved") or {})
            if isinstance(lease.get("reserved"), dict)
            else {}
        )
        consumed = {
            "tokens": max(0, int(lease.get("token_cap", 0) or 0)),
            "calls": max(0, int(lease.get("call_cap", 0) or 0)),
            "cost": max(0.0, float(lease.get("cost_cap", 0.0) or 0.0)),
            "tools": max(0, int(reserved.get("tools", 0) or 0)),
        }
        lease["consumed"] = consumed
        self.repo.update(
            child_id,
            budget_lease_json=json.dumps(lease, ensure_ascii=False),
        )
        return consumed

    def attach_coordinator(self, coordinator) -> None:
        self.coordinator = coordinator
        coordinator_state_root = getattr(coordinator, "state_root", None)
        if coordinator_state_root is not None:
            self.state_root = Path(coordinator_state_root).resolve()

    def _ensure_lease_keeper(self, child_id: str) -> None:
        if self.coordinator is None or self._closed:
            return
        with self._execution_lock:
            existing = self._lease_keepers.get(child_id)
            if existing is not None and existing[1].is_alive():
                return
            stop = threading.Event()
            thread = threading.Thread(
                target=self._lease_keeper_loop,
                args=(child_id, stop),
                name=f"kitt-lease-{child_id[:12]}",
                daemon=True,
            )
            self._lease_keepers[child_id] = (stop, thread)
            thread.start()

    def _lease_keeper_loop(
        self,
        child_id: str,
        stop: threading.Event,
    ) -> None:
        active_states = {
            "CREATED",
            "RUNNING",
            "QUEUED",
            "WAITING_APPROVAL",
        }
        try:
            while not stop.wait(self.LEASE_RENEW_INTERVAL_SECONDS):
                if self._closed or self.coordinator is None:
                    return
                child = self.repo.get(child_id)
                if child is None or child.state not in active_states:
                    return
                try:
                    self.coordinator.refresh_owner(child_id, ttl_seconds=180.0)
                    self.coordinator.gc_expired_leases()
                except Exception:
                    # Coordination renewal is best-effort here; the mutation
                    # fence itself still fails closed if the lease was lost.
                    continue
        finally:
            with self._execution_lock:
                current = self._lease_keepers.get(child_id)
                if current is not None and current[0] is stop:
                    self._lease_keepers.pop(child_id, None)

    def _stop_lease_keeper(self, child_id: str) -> None:
        with self._execution_lock:
            keeper = self._lease_keepers.pop(child_id, None)
        if keeper is not None:
            keeper[0].set()

    @_serialized
    def spawn(
        self,
        parent_conversation_id,
        parent_turn_id,
        name="child_task",
        task="",
        worker: Optional[Callable[[str], str]] = None,
        workspace_id=None,
        depth=1,
        model_profile="context",
        allowed_paths=None,
        enabled_tools=None,
        allowed_tools=None,
        token_budget=2048,
        timeout_seconds=120,
        security_context: Optional[ExecutionSecurityContext] = None,
        parent_capabilities=None,
        task_id: str | None = None,
        parent_request_id: str | None = None,
        agent_role: str | None = None,
        model_route: dict | None = None,
    ):
        # Reserved Clean-Room personas must never inherit a parent conversation,
        # model session, artifact store or child messaging channel. Host authority
        # routes them through the separately signed offline RE pipeline.
        cleanroom_personas = {"spec-extractor", "wine-implementer",
                              "cleanroom-spec-extractor", "cleanroom-wine-implementer"}
        candidate = str(name or "").strip().lower()
        profile_marker = str(task or "")[:600].lower()
        if (candidate in cleanroom_personas or
                any(f"[specialist profile: {slug}]" in profile_marker
                    for slug in cleanroom_personas)):
            raise PermissionError(
                "Clean-Room agents require kitt re cleanroom; retained-agent spawn "
                "shares host-managed context and is prohibited"
            )
        if security_context is not None and security_context.principal_type == "CHILD":
            raise PermissionError("Leaf child agents cannot spawn subagents")
        if self._closed:
            raise RuntimeError("ChildAgentManager is closed")
        if not self.enabled:
            raise PermissionError("Retained agents are disabled by runtime configuration")
        if not str(task).strip():
            raise ValueError("Child task must be non-empty")

        workspace = workspace_id or self.workspace_id
        if not workspace:
            raise ValueError("Child requires workspace_id")
        if depth > self.max_depth:
            raise ValueError("Child depth limit exceeded")

        # Active-worker capacity and the parent budget already bound admission.
        # A per-conversation sleep prevents genuine parallel fan-out.
        existing = self.repo.list(parent_conversation_id, 100)
        resident_states = {
            "CREATED", "RUNNING", "QUEUED", "WAITING_APPROVAL", "RETAINED", "IDLE"
        }
        resident_count = sum(child.state in resident_states for child in existing)
        if resident_count >= 10:
            raise ValueError("Resident child limit reached")
        active_count = sum(
            child.state in {"CREATED", "RUNNING", "QUEUED", "WAITING_APPROVAL"}
            for child in existing
        )
        if active_count >= self.max_children:
            raise ValueError("Child concurrency limit exceeded")

        tools = list(
            enabled_tools
            or allowed_tools
            or ["read_file", "search", "repository_map"]
        )
        parent_caps = (
            security_context.capabilities
            if security_context is not None
            else (
                parent_capabilities
                if parent_capabilities is not None
                else DEFAULT_CHILD_CAPABILITIES
            )
        )
        policy_caps = set(parent_caps)
        if agent_role is not None:
            from kitt.core.roles import POLICIES
            from kitt_protocol import AgentRole
            policy_caps &= set(POLICIES[AgentRole(agent_role)].capabilities)
        effective_caps = compute_child_privileges(tools, parent_caps, policy_caps)
        parent_path_scope = (
            None
            if security_context is None or security_context.path_scope is None
            else security_context.path_scope
        )
        paths = narrow_child_paths(
            self.root,
            allowed_paths or [],
            parent_path_scope,
        )

        child_security_context = (
            security_context.derive_child_context(
                child_id="pending",
                requested_capabilities=effective_caps,
                turn_id=parent_turn_id,
                workspace_policy_caps=effective_caps,
                allowed_paths=paths,
            )
            if security_context is not None
            else None
        )
        requested_timeout = float(timeout_seconds)
        if not math.isfinite(requested_timeout) or requested_timeout <= 0:
            raise ValueError("Child timeout must be positive and finite")
        timeout = min(requested_timeout, self.max_worker_seconds)
        child_id = f"child_{uuid.uuid4().hex}"
        budget_lease: dict[str, object] = {}
        if self._budget_allocator is not None:
            lease = self._budget_allocator(
                parent_turn_id,
                child_id,
                max(1, int(token_budget)),
            )
            budget_lease = asdict(lease) if hasattr(lease, "__dataclass_fields__") else dict(lease)
            reserved = budget_lease.get("reserved")
            remaining_ms = float(reserved.get("duration_ms", 0) or 0) if isinstance(reserved, dict) else 0.0
            if remaining_ms > 0:
                timeout = min(timeout, remaining_ms / 1000.0)

        isolation_mode = "SHARED"
        if self.coordinator is not None:
            try:
                isolation_mode = (
                    "WORKTREE"
                    if self.coordinator.is_git_repository()
                    else "SHARED"
                )
            except Exception:
                isolation_mode = "SHARED"
        parent_agent_id = (
            security_context.principal_id
            if security_context is not None
            and security_context.principal_type == "CHILD"
            else None
        )
        backend_name = (
            str(model_profile).split(":", 1)[1]
            if str(model_profile).startswith("external:")
            else "kitt"
        )
        lineage = {
            "agent_id": child_id,
            "parent_agent_id": parent_agent_id,
            "parent_turn_id": parent_turn_id,
            "root_task_id": parent_turn_id,
            "task_id": task_id,
            "parent_request_id": parent_request_id,
            "generation": int(depth),
            "role": agent_role or "IMPLEMENT",
            "backend": backend_name,
            "model": str(model_profile),
            "model_route": model_route,
            "context_fork_mode": "narrowed",
            "isolation_mode": isolation_mode,
            "budget_lease_id": str(budget_lease.get("id") or ""),
        }

        try:
            child = self.repo.create(
                parent_conversation_id,
                parent_turn_id,
                name,
                task,
                depth,
                model_profile,
                paths,
                tools,
                max(1, int(token_budget)),
                timeout,
                capabilities=effective_caps,
                security_context=(
                    None if child_security_context is None else child_security_context.to_dict()
                ),
                budget_lease=budget_lease,
                lineage=lineage,
                child_id=child_id,
            )
        except BaseException:
            self._settle_child_budget(child_id)
            raise
        try:
            if child_security_context is not None:
                child_security_context = child_security_context.with_turn(parent_turn_id)
                payload = child_security_context.to_dict()
                payload["principal_id"] = child.id
                self.repo.update(
                    child.id,
                    security_context_json=json.dumps(payload, ensure_ascii=False),
                )
                child = self.repo.get(child.id)
            self.repo.update(child.id, state="QUEUED", started_at=time.time())
            queued_child = self.repo.get(child.id)
            self._on_event(
                "ChildAgentSpawned",
                {
                    "child_id": child.id,
                    "name": name,
                    "task": task,
                    "budget_lease_id": str(budget_lease.get("id") or ""),
                    "lineage": lineage,
                },
            )
            self._ensure_lease_keeper(child.id)
            self._pool.submit(self._run_child, child.id, task, workspace, timeout, worker)
        except BaseException:
            self.repo.update(child.id, state="FAILED", error="worker admission failed", completed_at=time.time())
            self._stop_lease_keeper(child.id)
            self._settle_child_budget(child.id)
            raise
        return queued_child

    def _child_security_context(self, child) -> ExecutionSecurityContext:
        if child.security_context:
            payload = dict(child.security_context)
            payload["principal_id"] = child.id
            payload["conversation_id"] = child.parent_conversation_id
            payload["turn_id"] = child.parent_turn_id
            if (
                payload.get("fencing_subject_type") == "GOAL"
                and payload.get("fencing_subject_id")
                and payload.get("fencing_subject_conversation_id") is None
            ):
                payload["fencing_subject_conversation_id"] = (
                    child.parent_conversation_id
                )
            return ExecutionSecurityContext.from_dict(payload)
        return ExecutionSecurityContext(
            workspace_id=self.workspace_id,
            conversation_id=child.parent_conversation_id,
            turn_id=child.parent_turn_id,
            origin="AGENT",
            principal_type="CHILD",
            principal_id=child.id,
            capabilities=frozenset(child.capabilities),
            trace_id=uuid.uuid4().hex,
            parent_principal_id=child.parent_conversation_id,
            path_scope=(
                None if not child.allowed_paths else frozenset(child.allowed_paths)
            ),
        )

    def _build_run_payload(self, child, task: str) -> dict:
        security_context = self._child_security_context(child)
        execution_root = str(self.root)
        if self.coordinator is not None:
            worktree = self.coordinator.prepare_child(child.id)
            execution_root = worktree.path
            self.coordinator.mark_running(child.id)
        return {
            "mode": "run",
            "root": execution_root,
            "state_root": str(self.state_root),
            "child_id": child.id,
            "parent_conversation_id": child.parent_conversation_id,
            "runtime_conversation_id": (
                child.runtime_conversation_id or f"childconv_{child.id}"
            ),
            "task": task,
            "allowed_paths": child.allowed_paths,
            "security_context": security_context.to_dict(),
            "budget_lease": dict(getattr(child, "budget_lease", None) or {}),
            "lineage": dict(getattr(child, "lineage", None) or {}),
        }

    def _build_continue_payload(self, child, grant) -> dict:
        execution_root = str(self.root)
        if self.coordinator is not None:
            execution_root = self.coordinator.prepare_child(child.id).path
        return {
            "mode": "continue",
            "root": execution_root,
            "state_root": str(self.state_root),
            "child_id": child.id,
            "runtime_conversation_id": child.runtime_conversation_id,
            "lineage": dict(getattr(child, "lineage", None) or {}),
            "turn_id": child.current_task_id,
            "grant": {
                "approval_id": grant.approval_id,
                "turn_id": grant.turn_id,
                "conversation_id": grant.conversation_id,
                "workspace_id": grant.workspace_id,
                "action_hash": grant.action_hash,
                "granted_at": grant.granted_at,
                "expires_at": grant.expires_at,
                "nonce": grant.nonce,
            },
        }

    def _invoke_worker(self, child_id: str, payload: dict, timeout_seconds: float) -> dict:
        with self._execution_lock:
            child = self.repo.get(child_id)
            if child is None or child.state in TERMINAL_CHILD_STATES:
                raise RuntimeError("Child was cancelled before subprocess admission")
            process = subprocess.Popen(
                [sys.executable, "-m", "kitt.children.worker"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, cwd=str(self.root),
                env={**os.environ, "KITT_CHILD_PARENT_PID": str(os.getpid())},
                start_new_session=(sys.platform != "win32"),
            )
            self._processes[child_id] = process
        try:
            try:
                stdout, stderr = process.communicate(
                    json.dumps(payload), timeout=timeout_seconds
                )
            except subprocess.TimeoutExpired as exc:
                self._kill_tree(process)
                raise TimeoutError("child timed out") from exc
            if process.returncode != 0:
                raise RuntimeError(
                    f"child worker exited {process.returncode}: {stderr[-2000:]}"
                )
            marker = "KITT_CHILD_RESULT:"
            line = next(
                (line for line in reversed(stdout.splitlines()) if line.startswith(marker)),
                None,
            )
            if not line:
                raise RuntimeError("child worker returned no structured result")
            data = json.loads(line[len(marker) :])
            if not isinstance(data, dict):
                raise RuntimeError("child worker returned invalid result payload")
            return data
        finally:
            with self._execution_lock:
                self._processes.pop(child_id, None)

    def _execute_worker(self, child_id: str, task: str, timeout_seconds: float) -> dict:
        child = self.repo.get(child_id)
        if not child:
            raise ValueError("Child not found")
        return self._invoke_worker(
            child_id,
            self._build_run_payload(child, task),
            timeout_seconds,
        )

    def _continue_worker(self, child_id: str, grant, timeout_seconds: float) -> dict:
        child = self.repo.get(child_id)
        if not child:
            raise ValueError("Child not found")
        return self._invoke_worker(
            child_id,
            self._build_continue_payload(child, grant),
            timeout_seconds,
        )

    def _accumulate_tokens(self, child_id: str, delta: int) -> int:
        child = self.repo.get(child_id)
        if not child:
            return 0
        total = max(0, int(child.tokens_used)) + max(0, int(delta))
        self.repo.update(child_id, tokens_used=total)
        return total

    @_serialized
    def _mark_waiting_approval(self, child_id: str, result: dict) -> None:
        child = self.repo.get(child_id)
        if child is None or child.state in TERMINAL_CHILD_STATES:
            return
        turn_id = str(result.get("turn_id") or "")
        if not turn_id:
            raise RuntimeError("WAITING_APPROVAL result is missing turn_id")
        self._accumulate_tokens(child_id, int(result.get("tokens_used", 0) or 0))
        self._accumulate_budget_usage(child_id, result)
        self.repo.update(
            child_id,
            state="WAITING_APPROVAL",
            current_task_id=turn_id,
            completed_at=None,
            error=None,
        )
        self._on_event(
            "ChildAgentFinished",
            {
                "child_id": child_id,
                "status": "WAITING_APPROVAL",
                "approval_id": result.get("approval_id"),
                "turn_id": turn_id,
                "error": None,
            },
        )

    @_serialized
    def _complete_child(self, child_id: str, workspace_id: str, result: dict) -> None:
        child = self.repo.get(child_id)
        if not child or child.state in {"CANCELLED", "TIMED_OUT", "FAILED"}:
            return
        # A normal parent/daemon approval resume may already have completed the
        # retained child through ToolRegistry.on_approved_action_executed().
        # Do not create a duplicate artifact when the worker observes the same
        # single-use approval.
        if child.state == "COMPLETED" and child.result_artifact_id:
            return
        total_tokens = self._accumulate_tokens(
            child_id, int(result.get("tokens_used", 0) or 0)
        )
        usage = self._accumulate_budget_usage(child_id, result)
        if not result.get("success"):
            self._settle_child_budget(
                child_id,
                int(usage["tokens"]),
                int(usage["calls"]),
                float(usage["cost"]),
                int(usage["tools"]),
            )
            raise RuntimeError(result.get("error", "child worker failed"))

        output = str(result.get("output", ""))
        if self.coordinator is not None:
            self.coordinator.integrate_child(child_id, allowed_paths=child.allowed_paths)
        self._settle_child_budget(
            child_id,
            int(usage["tokens"]),
            int(usage["calls"]),
            float(usage["cost"]),
            int(usage["tools"]),
        )
        artifact = self.artifacts.put(
            workspace_id,
            output,
            "CHILD_RESULT",
            f"Result from retained child {child_id}",
            child.parent_conversation_id,
            child.parent_turn_id,
            metadata={
                "child_session_id": child_id,
                "runtime_conversation_id": child.runtime_conversation_id,
                "tokens_used": total_tokens,
            },
        )
        self.repo.update(
            child_id,
            state="COMPLETED",
            result_artifact_id=artifact.id,
            completed_at=time.time(),
            context_summary=output[-4000:],
            error=None,
        )
        self._stop_lease_keeper(child_id)
        self._on_event(
            "ChildAgentFinished",
            {
                "child_id": child_id,
                "status": "COMPLETED",
                "error": None,
                "tokens_used": total_tokens,
            },
        )

    def _run_child(
        self,
        child_id: str,
        task: str,
        workspace_id: str,
        timeout_seconds: float,
        worker=None,
    ) -> None:
        with self._execution_lock:
            child = self.repo.get(child_id)
            if child is None or child.state in TERMINAL_CHILD_STATES:
                return
            self.repo.update(child_id, state="RUNNING", task_started_at=time.time())
        self._on_event(
            "ChildAgentProgress",
            {
                "child_id": child_id,
                "status": "RUNNING",
                "summary": task[:80],
                "progress": 10,
            },
        )
        try:
            result = (
                {"success": True, "state": "COMPLETED", "output": worker(task), "tokens_used": 0}
                if worker is not None
                else self._execute_worker(child_id, task, timeout_seconds)
            )
            if result.get("state") == "WAITING_APPROVAL":
                self._mark_waiting_approval(child_id, result)
                return
            self._complete_child(child_id, workspace_id, result)
        except Exception as exc:
            self._fail_child(child_id, exc)

    @_serialized
    def _fail_child(self, child_id: str, exc: Exception) -> None:
        child = self.repo.get(child_id)
        if child is None or child.state in TERMINAL_CHILD_STATES:
            return
        state = "TIMED_OUT" if isinstance(exc, TimeoutError) else "FAILED"
        if self.coordinator is not None:
            self.coordinator.abandon_child(child_id, preserve_worktree=True)
        self._stop_lease_keeper(child_id)
        self.repo.update(child_id, state=state, error=str(exc), completed_at=time.time())
        if not self._budget_is_settled(child_id):
            usage = self._exhaust_budget_usage(child_id)
            self._settle_child_budget(child_id, int(usage["tokens"]), int(usage["calls"]),
                                      float(usage["cost"]), int(usage["tools"]))
        self._on_event("ChildAgentFinished", {"child_id": child_id, "status": state,
                      "error": str(exc), "tokens_used": int(child.tokens_used)})

    def _resume_child(self, child_id: str, workspace_id: str, grant, timeout_seconds: float) -> None:
        with self._execution_lock:
            child = self.repo.get(child_id)
            if child is None or child.state in TERMINAL_CHILD_STATES:
                return
            pending_turn_id = child.current_task_id
            self.repo.update(child_id, state="RUNNING", error=None)
        try:
            result = self._continue_worker(child_id, grant, timeout_seconds)
            if result.get("state") == "WAITING_APPROVAL":
                self._mark_waiting_approval(child_id, result)
                return
            if not result.get("success"):
                raise RuntimeError(result.get("error", "child approval resume failed"))
            if not pending_turn_id:
                raise RuntimeError("Child approval resume lost pending turn id")

            # TurnProcessor.continue_turn executes the approved host action.
            # The retained agent still needs a normal model turn to consume that
            # result and finish the remainder of its task.
            with self._execution_lock:
                child = self.repo.get(child_id)
                if child is None or child.state in TERMINAL_CHILD_STATES:
                    return
                self.repo.update(child_id, state="WAITING_APPROVAL", current_task_id=pending_turn_id, error=None)
            self.on_approved_action_executed(
                child_id,
                pending_turn_id,
                str(result.get("output", "")),
            )
        except Exception as exc:
            self._fail_child(child_id, exc)

    @staticmethod
    def _kill_tree(process) -> None:
        """Best-effort, idempotent process-tree shutdown.

        A child can exit between poll(), killpg() and wait(). Treat a missing
        process group as an already-completed cleanup instead of surfacing a
        teardown failure to the parent turn or test runner.
        """
        if process.poll() is not None:
            return
        try:
            if sys.platform != "win32":
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    return
                try:
                    process.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            else:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
        finally:
            try:
                process.kill()
            except (ProcessLookupError, OSError):
                pass
            except Exception:
                pass

    def inspect(self, child_id, conversation_id=None, workspace_id=None):
        return self.repo.get_scoped(child_id, conversation_id, workspace_id)

    def list(self, parent_conversation_id, limit=20):
        return self.repo.list(parent_conversation_id, limit)

    @_serialized
    def cancel(self, child_id, conversation_id=None, workspace_id=None):
        child = self.inspect(child_id, conversation_id, workspace_id)
        if not child or child.state in TERMINAL_CHILD_STATES:
            return False
        self.repo.update(
            child_id,
            state="CANCELLED",
            error="cancelled by user",
            completed_at=time.time(),
        )
        usage = self._exhaust_budget_usage(child_id)
        self._settle_child_budget(
            child_id,
            int(usage["tokens"]),
            int(usage["calls"]),
            float(usage["cost"]),
            int(usage["tools"]),
        )
        with self._execution_lock:
            process = self._processes.get(child_id)
        if process:
            self._kill_tree(process)
        if self.coordinator is not None:
            self.coordinator.abandon_child(child_id, preserve_worktree=True)
        self._stop_lease_keeper(child_id)
        self._on_event("ChildAgentFinished", {"child_id": child_id, "status": "CANCELLED", "error": "cancelled by user"})
        return True

    def cancel_for_turn(
        self,
        conversation_id: str,
        turn_id: str,
        *,
        workspace_id: Optional[str] = None,
    ) -> int:
        """Cancel only children owned by one parent conversation+turn."""
        cancelled = 0
        for child in self.repo.list(conversation_id, 100):
            if child.parent_turn_id != turn_id:
                continue
            if self.cancel(
                child.id,
                conversation_id=conversation_id,
                workspace_id=workspace_id or self.workspace_id,
            ):
                cancelled += 1
        return cancelled

    def wait(self, child_id, timeout=60.0):
        deadline = time.monotonic() + max(0.1, timeout)
        while time.monotonic() < deadline:
            child = self.repo.get(child_id)
            if child and child.state in TERMINAL_CHILD_STATES | {"WAITING_APPROVAL"}:
                return child
            time.sleep(0.02)
        return self.repo.get(child_id)

    def retain(self, child_id, conversation_id=None, workspace_id=None):
        child = self.inspect(child_id, conversation_id, workspace_id)
        if not child:
            return False
        if child.state not in {"COMPLETED", "IDLE", "RETAINED"}:
            raise ValueError(f"Cannot retain child in state {child.state}")
        self.repo.update(child_id, state="RETAINED")
        self._on_event(
            "ChildAgentRetained", {"child_id": child_id, "name": child.name}
        )
        return True

    @_serialized
    def assign_task(
        self,
        child_id,
        task,
        workspace_id=None,
        timeout_seconds=120.0,
        worker=None,
        conversation_id=None,
    ):
        if not self.enabled:
            raise PermissionError("Retained agents are disabled by runtime configuration")
        child = self.inspect(
            child_id, conversation_id, workspace_id or self.workspace_id
        )
        if not child:
            raise ValueError("Child not found")
        if child.state not in REUSABLE_CHILD_STATES:
            raise ValueError(f"Cannot assign task in state {child.state}")
        if child.tokens_used >= child.token_budget:
            raise ValueError("Child token budget exhausted")
        if not str(task).strip():
            raise ValueError("Child task must be non-empty")

        timeout = min(float(timeout_seconds), self.max_worker_seconds)
        self.repo.update(
            child_id,
            state="QUEUED",
            task=task,
            error=None,
            started_at=time.time(),
            completed_at=None,
            current_task_id=f"task_{uuid.uuid4().hex}",
            task_started_at=time.time(),
        )
        queued_child = self.repo.get(child_id)
        self._ensure_lease_keeper(child_id)
        self._pool.submit(
            self._run_child,
            child_id,
            task,
            workspace_id or self.workspace_id,
            timeout,
            worker,
        )
        return queued_child

    def resume_after_approval(
        self,
        child_id: str,
        grant,
        *,
        conversation_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
    ):
        if not self.enabled:
            raise PermissionError("Retained agents are disabled by runtime configuration")
        child = self.inspect(
            child_id,
            conversation_id,
            workspace_id or self.workspace_id,
        )
        if not child:
            raise ValueError("Child not found")
        if child.state != "WAITING_APPROVAL":
            raise ValueError(f"Child is not waiting for approval: {child.state}")
        if not child.current_task_id:
            raise ValueError("Child has no pending turn to resume")
        if grant.turn_id != child.current_task_id:
            raise PermissionError("Approval grant does not match child pending turn")
        if grant.conversation_id != child.runtime_conversation_id:
            raise PermissionError("Approval grant does not match child conversation")
        if grant.workspace_id != (workspace_id or self.workspace_id):
            raise PermissionError("Approval grant does not match child workspace")

        timeout = min(
            float(timeout_seconds or child.timeout_seconds), self.max_worker_seconds
        )
        self.repo.update(child_id, state="QUEUED", error=None, completed_at=None)
        self._ensure_lease_keeper(child_id)
        self._pool.submit(
            self._resume_child,
            child_id,
            workspace_id or self.workspace_id,
            grant,
            timeout,
        )
        return self.repo.get(child_id)

    def on_approved_action_executed(
        self, child_id: str, turn_id: str, output: str
    ) -> bool:
        """Continue a retained child after an approved action succeeds.

        The approved host action has already executed in the parent runtime.
        Starting a fresh continuation turn avoids replaying the approved action
        while preserving the retained child conversation/history. Completion is
        recorded only after that continuation turn actually finishes.
        """
        child = self.repo.get(child_id)
        if (
            not child
            or child.state != "WAITING_APPROVAL"
            or child.current_task_id != turn_id
        ):
            return False
        if self._closed or not self.enabled:
            return False
        if not self.workspace_id:
            raise ValueError("Child manager has no workspace_id")
        if child.tokens_used >= child.token_budget:
            self.repo.update(
                child_id,
                state="FAILED",
                error="Child token budget exhausted after approved action",
                completed_at=time.time(),
            )
            return False

        approved_output = str(output or "")[:8000]
        continuation_task = (
            "Continue the retained task after an approved host action. "
            "The approved action has already succeeded; do not repeat it. "
            "Use the retained conversation/history and finish the remaining work.\n\n"
            f"Approved host result:\n{approved_output}\n\n"
            f"Original retained task:\n{child.task}"
        )
        continuation_id = f"resume_{uuid.uuid4().hex}"
        self.repo.update(
            child_id,
            state="QUEUED",
            current_task_id=continuation_id,
            completed_at=None,
            error=None,
            context_summary=approved_output[-4000:],
        )
        self._on_event(
            "ChildAgentApprovalContinued",
            {
                "child_id": child_id,
                "approved_turn_id": turn_id,
                "continuation_id": continuation_id,
            },
        )
        timeout = min(float(child.timeout_seconds), self.max_worker_seconds)
        self._pool.submit(
            self._run_child,
            child_id,
            continuation_task,
            self.workspace_id,
            timeout,
            None,
        )
        return True

    def send_message(
        self,
        conversation_id,
        parent_id,
        child_id,
        sender_id,
        recipient_id,
        payload,
        kind="DIRECT",
        correlation_id=None,
        reply_to=None,
        trace_id=None,
    ):
        child = self.repo.get_scoped(child_id, conversation_id, self.workspace_id)
        if not child:
            raise ValueError("Child not found")
        if sender_id != parent_id and recipient_id != parent_id:
            if not self.allow_peer_agent_messages:
                raise PermissionError("Peer agent messages disabled")
            sender = self.repo.get_scoped(
                sender_id, conversation_id, self.workspace_id
            )
            recipient = self.repo.get_scoped(
                recipient_id, conversation_id, self.workspace_id
            )
            if not sender or not recipient:
                raise PermissionError("Peer child scope mismatch")
        message = self.messaging.send(
            conversation_id=conversation_id,
            parent_id=parent_id,
            child_id=child_id,
            sender_id=sender_id,
            recipient_id=recipient_id,
            payload=payload,
            kind=kind,
            correlation_id=correlation_id,
            reply_to=reply_to,
            trace_id=trace_id,
        )
        self._on_event(
            "ChildAgentMessageSent",
            {
                "message_id": message.id,
                "kind": kind,
                "correlation_id": correlation_id,
            },
        )
        return message

    def list_messages(self, conversation_id, child_id=None, limit=50):
        if child_id:
            child = self.repo.get_scoped(
                child_id, conversation_id, self.workspace_id
            )
            if not child:
                raise ValueError("Child not found")
        return self.messaging.list_messages(
            conversation_id, child_id=child_id, limit=limit
        )

    def ask(self, child_id, question, timeout=30.0):
        child = self.repo.get_scoped(child_id, workspace_id=self.workspace_id)
        if not child:
            raise ValueError("Child not found")
        correlation_id = f"corr_{uuid.uuid4().hex}"
        original = self.send_message(
            child.parent_conversation_id,
            child.parent_conversation_id,
            child.id,
            child.parent_conversation_id,
            child.id,
            {"question": question},
            kind="ASK",
            correlation_id=correlation_id,
        )

        def answer() -> None:
            try:
                result = self._execute_worker(
                    child.id,
                    "Parent asks a retained specialist question. "
                    f"Answer directly using retained context:\n{question}",
                    min(float(timeout), child.timeout_seconds),
                )
                if result.get("state") == "WAITING_APPROVAL":
                    self._mark_waiting_approval(child.id, result)
                    payload = {
                        "status": "WAITING_APPROVAL",
                        "approval_id": result.get("approval_id"),
                    }
                elif result.get("success"):
                    payload = {"answer": str(result.get("output", ""))}
                else:
                    payload = {"error": result.get("error", "child worker failed")}
                self.reply(child.id, original, payload)
            except Exception as exc:
                self.reply(child.id, original, {"error": str(exc)})

        self._pool.submit(answer)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            replies = self.messaging.list_replies(correlation_id)
            if replies:
                return {
                    "status": "ANSWERED",
                    "reply": replies[0].payload,
                    "correlation_id": correlation_id,
                }
            time.sleep(0.05)
        return {
            "status": "SENT",
            "correlation_id": correlation_id,
            "message_id": original.id,
        }

    def reply(self, child_id, original_message: ChildMessage, payload):
        child = self.repo.get_scoped(
            child_id, original_message.conversation_id, self.workspace_id
        )
        if not child:
            raise ValueError("Child not found")
        return self.send_message(
            child.parent_conversation_id,
            child.parent_conversation_id,
            child.id,
            child.id,
            original_message.sender_id,
            payload,
            kind="REPLY",
            correlation_id=original_message.correlation_id,
            reply_to=original_message.id,
        )

    def broadcast(self, parent_conversation_id, payload):
        return [
            self.send_message(
                parent_conversation_id,
                parent_conversation_id,
                child.id,
                parent_conversation_id,
                child.id,
                payload,
                kind="BROADCAST",
            )
            for child in self.list(parent_conversation_id, 50)
            if child.state in {"RUNNING", "QUEUED", "RETAINED", "IDLE"}
        ]

    def shutdown_all(self) -> None:
        with self._execution_lock:
            processes = list(self._processes.items())
            keepers = list(self._lease_keepers.items())
        for child_id, process in processes:
            self._kill_tree(process)
            child = self.repo.get(child_id)
            if child and child.state not in TERMINAL_CHILD_STATES:
                self.repo.update(
                    child_id,
                    state="CANCELLED",
                    error="cancelled during shutdown",
                    completed_at=time.time(),
                )
            if self.coordinator is not None:
                self.coordinator.release_owner(child_id)
        for child_id, (stop, _thread) in keepers:
            stop.set()
            if self.coordinator is not None:
                self.coordinator.release_owner(child_id)
        with self._execution_lock:
            self._lease_keepers.clear()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.shutdown_all()
        self._pool.shutdown(wait=False, cancel_futures=True)
