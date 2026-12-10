from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor, wait
import inspect
import json
import logging
import random
import threading
import time
import uuid
from typing import Optional

from kitt.goals.contract_store import ContractItemExhausted
from kitt.goals.service import GoalService
from kitt.history.database import HistoryDatabase


logger = logging.getLogger(__name__)


class LeaseLostError(RuntimeError):
    """Raised when a scheduler worker no longer owns the goal lease."""


class GoalScheduler:
    """Durable goal scheduler with lease ownership and active heartbeat renewal."""

    def __init__(
        self,
        db: HistoryDatabase,
        goal_service: GoalService,
        runtime_step_executor=None,
        poll_interval_seconds=5.0,
        event_callback=None,
        lease_duration_seconds: float = 30.0,
        token_budget_enforced=None,
    ):
        self.db = db
        self.goals = goal_service
        self.executor = runtime_step_executor
        self._executor_supports_fence = False
        self.set_executor(runtime_step_executor)
        self._token_budget_enforced = token_budget_enforced or (lambda: True)
        self.poll_interval = max(0.1, float(poll_interval_seconds))
        self.lease_duration = max(1.0, float(lease_duration_seconds))
        self._running = False
        self._task = None
        self._loop_ref = None
        self._wake = asyncio.Event()
        self._execution_pool = None
        self._pool_lock = threading.Lock()
        self._pool_stopped = False
        self._active_run_done = threading.Event()
        self._active_run_done.set()
        self.worker_id = f"scheduler_{uuid.uuid4().hex[:12]}"
        self._on_event = event_callback or (lambda *_: None)

    def set_executor(self, executor):
        self.executor = executor
        try:
            parameters = inspect.signature(executor).parameters.values()
            self._executor_supports_fence = any(
                p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "lease_id"
                for p in parameters
            )
        except (TypeError, ValueError):
            self._executor_supports_fence = False

    def wake(self):
        loop = self._loop_ref
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._wake.set)
            except RuntimeError:
                if not loop.is_closed():
                    raise

    def schedule_goal(
        self,
        goal_id,
        recurrence=None,
        heartbeat_enabled=True,
        next_run_delay_seconds=0.0,
        resume_policy="auto",
        retry_policy=None,
        owner_session_id=None,
    ):
        now = time.time()
        with self.db.get_connection() as connection:
            cursor = connection.execute(
                """UPDATE goals SET scheduled_at=?,next_run_at=?,recurrence=?,
                   heartbeat_enabled=?,resume_policy=?,retry_policy=?,
                   owner_session_id=?,updated_at=? WHERE id=?
                   AND state IN ('ACTIVE','PAUSED','RETRY_WAIT','RUNNING','WAITING_APPROVAL')""",
                (
                    now,
                    now + max(0.0, float(next_run_delay_seconds)),
                    recurrence,
                    int(bool(heartbeat_enabled)),
                    resume_policy,
                    json.dumps(retry_policy or {"max_retries": 3}),
                    owner_session_id,
                    now,
                    goal_id,
                ),
            )
        updated = cursor.rowcount == 1
        if updated:
            self.wake()
        return updated

    def claim_lease(
        self,
        goal_id: str,
        worker_id: str = "worker",
        lease_duration_seconds: float = 30.0,
    ) -> bool:
        now = time.time()
        duration = max(1.0, float(lease_duration_seconds))
        with self.db.get_connection() as connection:
            cursor = connection.execute(
                """UPDATE goals SET lease_id=?,lease_owner_id=?,lease_expires_at=?,lease_heartbeat_at=?
                   WHERE id=? AND (lease_expires_at IS NULL OR lease_expires_at<=?)""",
                (
                    f"lease_{uuid.uuid4().hex}",
                    worker_id,
                    now + duration,
                    now,
                    goal_id,
                    now,
                ),
            )
        return cursor.rowcount == 1

    def _claim(self, goal_id: str) -> Optional[str]:
        now = time.time()
        lease_id = f"lease_{uuid.uuid4().hex}"
        with self.db.get_connection() as connection:
            cursor = connection.execute(
                """UPDATE goals SET lease_id=?,lease_owner_id=?,lease_expires_at=?,
                   lease_heartbeat_at=?,state='RUNNING'
                   WHERE id=? AND state IN ('ACTIVE','RETRY_WAIT','RUNNING')
                   AND (lease_expires_at IS NULL OR lease_expires_at<=?)""",
                (
                    lease_id,
                    self.worker_id,
                    now + self.lease_duration,
                    now,
                    goal_id,
                    now,
                ),
            )
        return lease_id if cursor.rowcount == 1 else None

    def _owns_lease(self, goal_id: str, lease_id: str) -> bool:
        now = time.time()
        with self.db.get_connection() as connection:
            row = connection.execute(
                """SELECT 1 FROM goals
                   WHERE id=? AND lease_id=? AND lease_owner_id=?
                   AND state='RUNNING' AND lease_expires_at>?""",
                (goal_id, lease_id, self.worker_id, now),
            ).fetchone()
        return row is not None

    def _heartbeat_lease_once(self, goal_id: str, lease_id: str) -> bool:
        now = time.time()
        with self.db.get_connection() as connection:
            cursor = connection.execute(
                """UPDATE goals SET lease_expires_at=?,lease_heartbeat_at=?
                   WHERE id=? AND lease_id=? AND lease_owner_id=? AND state='RUNNING'""",
                (
                    now + self.lease_duration,
                    now,
                    goal_id,
                    lease_id,
                    self.worker_id,
                ),
            )
        return cursor.rowcount == 1

    def _call_executor(self, goal, lease_id: str):
        if self._executor_supports_fence:
            return self.executor(goal, lease_id=lease_id, lease_owner_id=self.worker_id)
        return self.executor(goal)

    def _run_leased_executor(self, goal, lease_id):
        if self._pool_stopped or not self._owns_lease(goal.id, lease_id):
            raise LeaseLostError(f"Scheduler lease lost before executing goal {goal.id}")
        return self._call_executor(goal, lease_id)

    def _execute_with_heartbeat(self, goal, lease_id: str):
        # Reuse one blocking executor worker. The scheduling caller supervises
        # its lease; no per-goal heartbeat thread or event loop is required.
        with self._pool_lock:
            if self._pool_stopped:
                raise LeaseLostError("Scheduler execution is stopped")
            if self._execution_pool is None:
                self._execution_pool = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="kitt-goal-executor")
            future = self._execution_pool.submit(self._run_leased_executor, goal, lease_id)
        interval = max(0.25, min(10.0, self.lease_duration / 3.0))
        lease_lost = False
        while not wait((future,), timeout=interval).done:
            if lease_lost:
                continue
            try:
                lease_lost = not self._heartbeat_lease_once(goal.id, lease_id)
            except Exception:
                lease_lost = True
                logger.exception("Goal lease heartbeat failed for %s", goal.id)
            if lease_lost:
                future.cancel()
        if lease_lost or not self._owns_lease(goal.id, lease_id):
            raise LeaseLostError(
                f"Scheduler lease lost while executing goal {goal.id}"
            )
        return future.result()

    @staticmethod
    def _continuation_delay(attempts):
        return min(300.0, max(5.0, 5.0 * (2 ** min(max(0, attempts), 5))
                   * random.uniform(0.8, 1.2)))

    def _release(
        self,
        goal_id,
        lease_id,
        *,
        state,
        next_run=None,
        error=None,
    ) -> bool:
        with self.db.get_connection() as connection:
            if state == "SUCCEEDED":
                connection.execute("BEGIN IMMEDIATE")
                if not self.goals.contracts.is_complete(goal_id, connection):
                    raise ValueError(
                        "Cannot release unfinished contract goal as SUCCEEDED"
                    )
            cursor = connection.execute(
                """UPDATE goals SET state=?,next_run_at=?,last_error=?,updated_at=?,
                   lease_id=NULL,lease_owner_id=NULL,lease_expires_at=NULL,
                   lease_heartbeat_at=NULL
                   WHERE id=? AND lease_id=? AND lease_owner_id=?""",
                (
                    state,
                    next_run,
                    error,
                    time.time(),
                    goal_id,
                    lease_id,
                    self.worker_id,
                ),
            )
        return cursor.rowcount == 1

    @staticmethod
    def _contract_done_evidence_valid(result) -> bool:
        if not isinstance(result, dict):
            return False
        evidence = result.get("contract_evidence")
        if not isinstance(evidence, dict):
            return False
        verification = evidence.get("verification")
        validation = evidence.get("validation")
        return (
            isinstance(verification, dict)
            and verification.get("success") is True
            and isinstance(validation, dict)
            and str(validation.get("verdict") or "").upper() == "OK"
            and bool(validation.get("evidence"))
        )

    @staticmethod
    def _recurrence_seconds(value):
        if not value:
            return None
        raw = str(value).strip().lower()
        if raw.isdigit():
            return float(raw)
        for prefix in ("every:", "seconds:"):
            if raw.startswith(prefix):
                return max(1.0, float(raw.split(":", 1)[1]))
        raise ValueError(
            "recurrence must be integer seconds, every:<seconds>, or seconds:<seconds>"
        )

    def _budget_reason(self, goal, now):
        if (self._token_budget_enforced() and goal.token_budget is not None
                and goal.tokens_used >= goal.token_budget):
            return "token budget exceeded"
        if goal.turns_used >= goal.max_turns:
            return "turn budget exceeded"
        if now - goal.started_at >= goal.max_wall_seconds:
            return "wall time budget exceeded"
        if goal.max_cost > 0 and goal.cost_used >= goal.max_cost:
            return "cost budget exceeded"
        if goal.failures_used >= goal.max_failures:
            return "failure budget exceeded"
        if goal.retries_used >= goal.max_retries:
            return "retry budget exceeded"
        if goal.children_used >= goal.max_children:
            return "child budget exceeded"
        return None

    def _record_retry_failure(self, goal_id: str, error: str) -> dict:
        current = self.goals.get(goal_id)
        if current is None:
            return {"status": "FAILED", "error": error}

        retries = current.retries_used + 1
        failures = current.failures_used + 1
        with self.db.get_connection() as connection:
            connection.execute(
                "UPDATE goals SET retries_used=?,failures_used=? WHERE id=?",
                (retries, failures, goal_id),
            )

        exhausted = retries >= current.max_retries or failures >= current.max_failures
        if exhausted:
            return {
                "status": "PAUSED_BUDGET_EXCEEDED",
                "error": error,
                "retries": retries,
                "failures": failures,
            }

        # Use the existing host-owned classification, not a model instruction.
        from kitt.goals.executor import GoalStepExecutor

        category = GoalStepExecutor._blocked_category(error)
        if category == "POLICY":
            return {
                "status": "PAUSED_POLICY",
                "error": error,
                "retries": retries,
                "failures": failures,
            }
        base_delay = min(300.0, 5.0 * (2 ** min(retries, 5)))
        if category == "ENVIRONMENT":
            base_delay = max(90.0, base_delay)
        elif category == "RESOLVABLE":
            base_delay = min(base_delay, 10.0)
        backoff = min(300.0, base_delay * random.uniform(0.85, 1.15))
        return {
            "status": "RETRY_WAIT",
            "error": error,
            "retry_in": backoff,
            "retries": retries,
            "failures": failures,
        }

    def check_and_execute_due(self):
        now = time.time()
        with self.db.get_connection() as connection:
            rows = connection.execute(
                """SELECT * FROM goals
                   WHERE state IN ('ACTIVE','RETRY_WAIT','RUNNING') AND heartbeat_enabled=1
                   AND (next_run_at IS NULL OR next_run_at<=?)
                   AND (lease_expires_at IS NULL OR lease_expires_at<=?)
                   ORDER BY updated_at ASC""",
                (now, now),
            ).fetchall()
            due = [self.goals._goal(row, connection) for row in rows]

        results = []
        for goal in due:
            reason = self._budget_reason(goal, now)
            if reason:
                self.goals.update_state(
                    goal.id,
                    "PAUSED_BUDGET_EXCEEDED",
                    reason,
                    conversation_id=goal.conversation_id,
                )
                results.append(
                    {
                        "goal_id": goal.id,
                        "status": "PAUSED_BUDGET_EXCEEDED",
                        "reason": reason,
                    }
                )
                continue

            lease_id = self._claim(goal.id)
            if not lease_id:
                continue

            if self.executor is None:
                self._release(
                    goal.id,
                    lease_id,
                    state="ACTIVE",
                    next_run=now + max(5.0, self.poll_interval),
                    error="scheduler executor unavailable",
                )
                results.append(
                    {"goal_id": goal.id, "status": "DUE_NO_EXECUTOR"}
                )
                continue

            try:
                contract_item = self.goals.begin_contract_attempt(
                    goal.id,
                    lease_id=lease_id,
                    lease_owner_id=self.worker_id,
                )
            except ContractItemExhausted as exc:
                self._release(
                    goal.id,
                    lease_id,
                    state="FAILED",
                    next_run=None,
                    error=str(exc),
                )
                self._on_event(
                    "GoalContractItemExhausted",
                    {"goal_id": goal.id, "error": str(exc)},
                )
                results.append(
                    {"goal_id": goal.id, "status": "ITEM_EXHAUSTED", "error": str(exc)}
                )
                continue

            try:
                self._on_event(
                    "GoalSchedulerRun",
                    {"goal_id": goal.id, "lease_id": lease_id},
                )
                result = self._execute_with_heartbeat(goal, lease_id)
                if not self._owns_lease(goal.id, lease_id):
                    raise LeaseLostError(
                        f"Scheduler lease lost before committing goal {goal.id}"
                    )
                status = (
                    str(result.get("status", "FAILED"))
                    if isinstance(result, dict)
                    else "SUCCEEDED"
                )
                tokens = int(result.get("tokens", 0)) if isinstance(result, dict) else 0
                cost = float(result.get("cost", 0.0)) if isinstance(result, dict) else 0.0
                self.goals.charge(goal.id, tokens, turn=True, cost=cost)

                if contract_item is not None:
                    retry_in = self._continuation_delay(contract_item.attempts)
                    if status == "ITEM_DONE":
                        if not self._contract_done_evidence_valid(result):
                            raise RuntimeError(
                                "Contract executor returned ITEM_DONE without "
                                "authoritative verification and validation evidence"
                            )
                        outcome = "DONE"
                        next_run = time.time()
                    elif status == "SUCCEEDED":
                        raise RuntimeError(
                            "Unqualified SUCCEEDED cannot advance a contract item"
                        )
                    elif status == "WAITING_APPROVAL":
                        outcome = "WAITING_APPROVAL"
                        next_run = None
                    elif status == "INCOMPLETE":
                        # Per-turn host budget checkpoints continue the item
                        # without exhausting its retry allowance. The parent
                        # Goal still charges the turn and enforces its budgets.
                        checkpoint = (
                            isinstance(result, dict)
                            and result.get("block_reason") == "RESOLVABLE"
                            and str(result.get("error") or "").startswith(
                                "Execution budget checkpoint:"
                            )
                        )
                        outcome = "CHECKPOINT" if checkpoint else "RETRY"
                        next_run = time.time() + retry_in
                    elif status in {
                        "BLOCKED", "ITEM_EXHAUSTED", "REVIEW_EXHAUSTED", "STAGNATION_EXHAUSTED"
                    }:
                        outcome = "BLOCKED"
                        next_run = None
                    else:
                        message = (
                            result.get("error", status)
                            if isinstance(result, dict)
                            else status
                        )
                        raise RuntimeError(message)

                    committed = self.goals.commit_contract_outcome(
                        goal.id,
                        contract_item.id,
                        lease_id=lease_id,
                        lease_owner_id=self.worker_id,
                        outcome=outcome,
                        feedback=(result.get("error", "") if isinstance(result, dict) else ""),
                        evidence=(result.get("contract_evidence") or result.get("evidence") or {})
                        if isinstance(result, dict)
                        else {},
                        next_run=next_run,
                    )
                    effective_status = status
                    if outcome == "DONE":
                        self._on_event(
                            "GoalContractItemDone",
                            {
                                "goal_id": goal.id,
                                "item_id": contract_item.id,
                                "local_id": contract_item.local_id,
                                "goal_state": committed["goal_state"],
                            },
                        )
                    elif outcome in {"RETRY", "CHECKPOINT"}:
                        if committed["goal_state"] == "FAILED":
                            effective_status = "ITEM_EXHAUSTED"
                            self._on_event(
                                "GoalContractItemExhausted",
                                {
                                    "goal_id": goal.id,
                                    "item_id": contract_item.id,
                                    "local_id": contract_item.local_id,
                                },
                            )
                        else:
                            self._on_event(
                                "GoalSchedulerBudgetCheckpoint" if outcome == "CHECKPOINT"
                                else "GoalSchedulerVerificationRetry",
                                {
                                    "goal_id": goal.id,
                                    "local_id": contract_item.local_id,
                                    "retry_in": retry_in,
                                },
                            )
                    elif outcome == "BLOCKED":
                        self._on_event(
                            "GoalSchedulerGovernanceStopped",
                            {
                                "goal_id": goal.id,
                                "local_id": contract_item.local_id,
                                "reason": result.get("block_reason") or status,
                            },
                        )
                    results.append(
                        {
                            "goal_id": goal.id,
                            "status": effective_status,
                            "result": result,
                            "contract": committed,
                        }
                    )
                    continue

                if status == "WAITING_APPROVAL":
                    self._release(
                        goal.id,
                        lease_id,
                        state="WAITING_APPROVAL",
                        error=None,
                    )
                elif status == "SUCCEEDED":
                    delay = self._recurrence_seconds(goal.recurrence)
                    if delay is None:
                        self._release(
                            goal.id,
                            lease_id,
                            state="SUCCEEDED",
                            next_run=None,
                        )
                    else:
                        self._release(
                            goal.id,
                            lease_id,
                            state="ACTIVE",
                            next_run=time.time() + delay,
                        )
                elif status in {"REVIEW_EXHAUSTED", "STAGNATION_EXHAUSTED"}:
                    message = (
                        result.get("error", status)
                        if isinstance(result, dict)
                        else status
                    )
                    self._release(
                        goal.id,
                        lease_id,
                        state="FAILED",
                        next_run=None,
                        error=message,
                    )
                    self._on_event(
                        "GoalSchedulerGovernanceStopped",
                        {"goal_id": goal.id, "reason": status},
                    )
                elif status == "INCOMPLETE":
                    # Verification gaps are normal autonomous work, not an
                    # infrastructure failure. Requeue without consuming the
                    # failure/retry budgets; max_turns/max_wall_seconds/cost
                    # remain the hard bounds for autonomous completion.
                    retry_in = self._continuation_delay(goal.turns_used)
                    message = (
                        result.get("error", "completion verification incomplete")
                        if isinstance(result, dict)
                        else "completion verification incomplete"
                    )
                    self._release(
                        goal.id,
                        lease_id,
                        state="ACTIVE",
                        next_run=time.time() + retry_in,
                        error=message,
                    )
                    self._on_event(
                        "GoalSchedulerVerificationRetry",
                        {"goal_id": goal.id, "retry_in": retry_in},
                    )
                else:
                    message = (
                        result.get("error", status)
                        if isinstance(result, dict)
                        else status
                    )
                    raise RuntimeError(message)

                results.append(
                    {"goal_id": goal.id, "status": status, "result": result}
                )
            except LeaseLostError as exc:
                # Fencing: a stale worker must not charge budgets or update goal
                # state after another worker owns the lease.
                self._on_event(
                    "GoalSchedulerLeaseLost",
                    {"goal_id": goal.id, "lease_id": lease_id, "error": str(exc)},
                )
                results.append(
                    {"goal_id": goal.id, "status": "LEASE_LOST", "error": str(exc)}
                )
                continue
            except Exception as exc:
                if not self._owns_lease(goal.id, lease_id):
                    self._on_event(
                        "GoalSchedulerLeaseLost",
                        {"goal_id": goal.id, "lease_id": lease_id, "error": str(exc)},
                    )
                    results.append(
                        {"goal_id": goal.id, "status": "LEASE_LOST", "error": str(exc)}
                    )
                    continue
                retry = self._record_retry_failure(goal.id, str(exc))
                if retry["status"] == "PAUSED_POLICY":
                    self._release(
                        goal.id,
                        lease_id,
                        state="PAUSED",
                        next_run=None,
                        error=str(exc),
                    )
                    self._on_event(
                        "GoalSchedulerGovernanceStopped",
                        {"goal_id": goal.id, "reason": "POLICY"},
                    )
                    results.append(
                        {
                            "goal_id": goal.id,
                            "status": "PAUSED_POLICY",
                            "error": str(exc),
                        }
                    )
                elif retry["status"] == "PAUSED_BUDGET_EXCEEDED":
                    self._release(
                        goal.id,
                        lease_id,
                        state="PAUSED_BUDGET_EXCEEDED",
                        next_run=None,
                        error=str(exc),
                    )
                    self._on_event(
                        "GoalSchedulerFailure",
                        {"goal_id": goal.id, "error": str(exc), "terminal": True},
                    )
                    results.append(
                        {
                            "goal_id": goal.id,
                            "status": "PAUSED_BUDGET_EXCEEDED",
                            "error": str(exc),
                        }
                    )
                else:
                    backoff = retry["retry_in"]
                    self._release(
                        goal.id,
                        lease_id,
                        state="RETRY_WAIT",
                        next_run=time.time() + backoff,
                        error=str(exc),
                    )
                    self._on_event(
                        "GoalSchedulerFailure",
                        {"goal_id": goal.id, "error": str(exc)},
                    )
                    self._on_event(
                        "GoalSchedulerRetry",
                        {"goal_id": goal.id, "retry_in": backoff},
                    )
                    results.append(
                        {
                            "goal_id": goal.id,
                            "status": "STEP_FAILED",
                            "error": str(exc),
                            "retry_in": backoff,
                        }
                    )
        return results

    def start(self, interval_seconds=None):
        if interval_seconds is not None:
            self.poll_interval = max(0.1, float(interval_seconds))
        if self._running and self._task is not None and not self._task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Daemon owns the async scheduler lifecycle. No hidden worker thread.
            self._running = False
            self._task = None
            return
        self._running = True
        with self._pool_lock:
            self._pool_stopped = False
        self._loop_ref = loop
        self._task = loop.create_task(self._loop())

    def _next_delay(self):
        now = time.time()
        with self.db.get_connection() as connection:
            deadline = connection.execute(
                "SELECT MIN(MAX(COALESCE(next_run_at,?),COALESCE(lease_expires_at,?))) "
                "FROM goals WHERE state IN ('ACTIVE','RETRY_WAIT','RUNNING') "
                "AND heartbeat_enabled=1", (now, now),
            ).fetchone()[0]
        # Other processes can change SQLite without an in-process wake event.
        reconcile_interval = max(30.0, self.poll_interval)
        return min(reconcile_interval, max(0.01, deadline - now)) if deadline is not None else reconcile_interval

    def _run_due_blocking(self):
        self._active_run_done.clear()
        try:
            return self.check_and_execute_due()
        finally:
            self._active_run_done.set()

    async def _loop(self):
        try:
            while self._running:
                self._wake.clear()
                try:
                    # LLM-backed goal steps are blocking. Keep them off the daemon
                    # event loop so IPC/attach/cancel remain responsive.
                    await asyncio.to_thread(self._run_due_blocking)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("GoalScheduler loop failure")
                delay = await asyncio.to_thread(self._next_delay)
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=delay)
                except TimeoutError:
                    pass
        finally:
            if self._task is asyncio.current_task():
                self._running = False
                self._loop_ref = None

    def stop(self, wait_timeout: float = 30.0):
        self._running = False
        with self._pool_lock:
            self._pool_stopped = True
        self.wake()
        self._loop_ref = None
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None
        if not self._active_run_done.wait(timeout=max(0.0, float(wait_timeout))):
            logger.warning(
                "GoalScheduler shutdown timed out while an execution is still active"
            )
        with self._pool_lock:
            pool, self._execution_pool = self._execution_pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
