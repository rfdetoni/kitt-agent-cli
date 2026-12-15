"""Bounded, host-owned task readiness and evidence over the existing EventLedger.

Plans are optional model proposals. They never grant permissions, execute arbitrary
check commands, or treat a child report as verification of the integrated workspace.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import uuid
from pathlib import Path

from kitt_protocol import AgentRole, HostExecutionState, SubagentReport
from kitt.security.workspace_fs import WorkspaceFileSystem
from kitt.validation.orchestrator import VerificationOrchestrator


class TaskPlanCoordinator:
    _UNSET = object()
    MAX_TASKS = 12
    MAX_BYTES = 32768

    def __init__(self, ledger, root, children=None, *, max_iterations=3):
        self.ledger = ledger
        self.root = Path(root).resolve()
        self.fs = WorkspaceFileSystem(root)
        self.children = children
        self.max_iterations = max(1, min(3, int(max_iterations)))
        self._lock = threading.RLock()
        # Single-entry immutable plan snapshot, keyed by ledger sequence.
        # Round paths (context/host_state/verification) read it without
        # copying; writers copy-on-write via _plan_for_write/_save. The
        # snapshot object must never be mutated in place.
        self._plan_cache_key = None
        self._plan_cache = None

    def _events(self, conversation_id, turn_id):
        if self.ledger is None:
            raise RuntimeError("Task plans require a durable EventLedger")
        cursor = 0
        while True:
            batch = self.ledger.events(
                conversation_id, turn_id=turn_id, after_sequence=cursor, limit=1000
            )
            if not batch:
                return
            yield from batch
            cursor = batch[-1].sequence

    @staticmethod
    def _copy_plan(plan):
        # Plans are a bounded JSON wire contract (MAX_BYTES); a structural
        # JSON copy is the isolation boundary for external/mutating callers.
        # It runs on writes and public returns, never on the round path.
        if plan is None:
            return None
        try:
            return json.loads(json.dumps(plan))
        except (TypeError, ValueError):
            # Non-JSON values can only arrive via a foreign ledger payload;
            # isolation still wins over the no-copy round path here.
            return copy.deepcopy(plan)

    def _plan_snapshot(self, conversation_id, turn_id):
        """Latest plan as an immutable snapshot (never mutate the result).

        The real ledger deserializes payloads fresh from SQLite, so the
        payload is already caller-owned; caching it by event sequence lets
        every round reuse one object with zero copies. A newer event (this
        or another writer) changes the sequence and replaces the snapshot.
        """
        with self._lock:
            latest = getattr(self.ledger, "latest_event", None)
            if callable(latest):
                event = latest(
                    conversation_id, "TaskPlanUpdated", turn_id=turn_id
                )
            else:
                event = None
                for candidate in self._events(conversation_id, turn_id):
                    if candidate.event_type == "TaskPlanUpdated":
                        event = candidate
            if event is None:
                self._plan_cache_key = None
                self._plan_cache = None
                return None
            key = (conversation_id, turn_id, event.sequence)
            if key != self._plan_cache_key:
                self._plan_cache_key = key
                self._plan_cache = event.payload
            return self._plan_cache

    def _plan_for_write(self, conversation_id, turn_id):
        """Copy-on-write plan for a mutating path; snapshot stays intact."""
        return self._copy_plan(self._plan_snapshot(conversation_id, turn_id))

    def inspect(self, conversation_id, turn_id):
        # Public boundary: callers may mutate the result, so hand out a copy.
        return self._copy_plan(self._plan_snapshot(conversation_id, turn_id))

    def _save(self, conversation_id, turn_id, plan):
        plan["revision"] += 1
        # Stable event identity is a cross-process optimistic concurrency gate:
        # two writers cannot commit different payloads at the same revision.
        event_key = hashlib.sha256(
            f"{conversation_id}:{turn_id}:{plan['plan_id']}".encode("utf-8")
        ).hexdigest()[:32]
        record = self.ledger.append_event(
            conversation_id, "TaskPlanUpdated", plan, turn_id=turn_id,
            source="task-plan", event_id=f"task-plan-{event_key}-r{plan['revision']}",
        )
        # Cache/return the ledger's stored payload, not the raw plan: the
        # ledger redacts sensitive values on append, and the snapshot must
        # never resurrect the unredacted form into later context.
        stored = getattr(record, "payload", None)
        with self._lock:
            sequence = getattr(record, "sequence", None)
            if sequence is not None and isinstance(stored, dict):
                self._plan_cache_key = (conversation_id, turn_id, sequence)
                self._plan_cache = stored
            else:
                self._plan_cache_key = None
                self._plan_cache = None
        # The cached snapshot stays host-owned; external callers get a copy.
        return self._copy_plan(stored if isinstance(stored, dict) else plan)

    @staticmethod
    def _strings(value, name, maximum=64):
        if (
            not isinstance(value, list)
            or len(value) > maximum
            or any(not isinstance(v, str) or not v.strip() or len(v) > 256 for v in value)
        ):
            raise ValueError(f"{name} must be a bounded list of non-empty strings")
        if len(set(value)) != len(value):
            raise ValueError(f"duplicate {name}")
        return list(value)

    def submit(self, conversation_id, turn_id, proposal, security_context):
        with self._lock:
            if self._plan_snapshot(conversation_id, turn_id) is not None:
                raise ValueError("A plan already exists for this turn; inspect and continue it")
            if (
                not isinstance(proposal, dict)
                or len(json.dumps(proposal).encode()) > self.MAX_BYTES
            ):
                raise ValueError("Plan proposal exceeds the bounded wire contract")
            if set(proposal) - {"schema_version", "objective", "tasks"}:
                raise ValueError("Unknown plan proposal field")
            if proposal.get("schema_version") != 1:
                raise ValueError("Unsupported plan schema version")
            objective = proposal.get("objective")
            if not isinstance(objective, str) or not objective.strip() or len(objective) > 2000:
                raise ValueError("Plan objective must contain 1 to 2000 characters")
            raw_tasks = proposal.get("tasks")
            if not isinstance(raw_tasks, list) or not 1 <= len(raw_tasks) <= self.MAX_TASKS:
                raise ValueError(f"Plan must contain 1 to {self.MAX_TASKS} tasks")
            tasks = []
            for raw in raw_tasks:
                if not isinstance(raw, dict) or set(raw) - {
                    "local_id",
                    "title",
                    "role",
                    "depends_on",
                    "check_ids",
                    "paths",
                }:
                    raise ValueError("Invalid task proposal fields")
                local_id, title = raw.get("local_id"), raw.get("title")
                if not isinstance(local_id, str) or not local_id or len(local_id) > 64:
                    raise ValueError("Invalid task local_id")
                if not isinstance(title, str) or not title.strip() or len(title) > 1000:
                    raise ValueError("Invalid task title")
                paths = self._strings(raw.get("paths", []), "paths")
                role = str(AgentRole(raw.get("role", "IMPLEMENT")))
                check_ids = self._strings(raw.get("check_ids", []), "check_ids", 24)
                if role in {"IMPLEMENT", "VERIFY"} and not paths and not check_ids:
                    raise ValueError("Implementation and verification tasks require concrete paths or registered checks")
                for path in paths:
                    self.fs.relative(path)
                    security_context.assert_path_allowed(path)
                    # Concrete paths make evidence freshness explicit and bounded.
                    if path == "." or self.fs.absolute_lexical(path).is_dir():
                        raise ValueError("Task paths must name concrete files")
                tasks.append(
                    {
                        "task_id": str(uuid.uuid4()),
                        "local_id": local_id,
                        "title": title,
                        "role": role,
                        "depends_on": self._strings(raw.get("depends_on", []), "depends_on", 12),
                        "check_ids": check_ids,
                        "paths": paths,
                        "status": "PENDING",
                        "attempts": 0,
                        "checks": {},
                        "child_id": None,
                        "verified_digest": None,
                    }
                )
            by_label = {t["local_id"]: t for t in tasks}
            if len({p for t in tasks for p in t["paths"]}) > 64:
                raise ValueError("Plan exceeds 64 concrete paths")
            if len({c for t in tasks for c in t["check_ids"]}) > 24:
                raise ValueError("Plan exceeds 24 distinct registered checks")
            if len(by_label) != len(tasks):
                raise ValueError("Duplicate task label")
            visited, active = set(), set()

            def visit(label):
                if label not in by_label:
                    raise ValueError("Unknown dependency")
                if label in active:
                    raise ValueError("Cyclic task dependencies")
                if label in visited:
                    return
                active.add(label)
                for dependency in by_label[label]["depends_on"]:
                    visit(dependency)
                active.remove(label)
                visited.add(label)

            for label in by_label:
                visit(label)
            plan = {
                "schema_version": 1,
                "plan_id": str(uuid.uuid4()),
                "objective": objective,
                "revision": 0,
                "tasks": tasks,
            }
            return self._save(conversation_id, turn_id, plan)

    def patch(self, conversation_id, turn_id, expected_revision, changes, security_context):
        """Apply bounded field deltas to pending tasks, never reset execution evidence."""
        with self._lock:
            plan = self._plan_for_write(conversation_id, turn_id)
            if not plan:
                raise ValueError("No task plan for this turn")
            if type(expected_revision) is not int or expected_revision != plan["revision"]:
                raise ValueError("Stale task plan revision")
            if not isinstance(changes, list) or not 1 <= len(changes) <= self.MAX_TASKS:
                raise ValueError("changes must contain 1..12 task deltas")
            seen = set()
            by_label = {item["local_id"]: item for item in plan["tasks"]}
            for change in changes:
                if not isinstance(change, dict) or not (
                    {"local_id"} < set(change) <=
                    {"local_id", "title", "paths", "check_ids", "depends_on"}
                ):
                    raise ValueError("Invalid task delta fields")
                label = change["local_id"]
                if not isinstance(label, str) or label in seen or label not in by_label:
                    raise ValueError("Unknown or duplicate task delta")
                seen.add(label)
                task = by_label[label]
                if task["status"] != "PENDING" or task["child_id"]:
                    raise ValueError("Only undelegated pending tasks may be patched")
                if "title" in change:
                    title = change["title"]
                    if not isinstance(title, str) or not title.strip() or len(title) > 1000:
                        raise ValueError("Invalid task title")
                    task["title"] = title
                for field in ("paths", "check_ids", "depends_on"):
                    if field not in change:
                        continue
                    values = self._strings(change[field], field, 24 if field == "check_ids" else 12)
                    if field == "paths":
                        for path in values:
                            self.fs.relative(path)
                            security_context.assert_path_allowed(path)
                            if path == "." or self.fs.absolute_lexical(path).is_dir():
                                raise ValueError("Task paths must name concrete files")
                    task[field] = values
                if task["role"] in {"IMPLEMENT", "VERIFY"} and not task["paths"] and not task["check_ids"]:
                    raise ValueError("Task requires scope or registered checks")

            if len({p for t in plan["tasks"] for p in t["paths"]}) > 64:
                raise ValueError("Plan exceeds 64 concrete paths")
            if len({c for t in plan["tasks"] for c in t["check_ids"]}) > 24:
                raise ValueError("Plan exceeds 24 distinct checks")
            visited, active = set(), set()
            def visit(label):
                if label not in by_label:
                    raise ValueError("Unknown task dependency")
                if label in active:
                    raise ValueError("Cyclic task dependencies")
                if label in visited:
                    return
                active.add(label)
                for previous in by_label[label]["depends_on"]:
                    visit(previous)
                active.remove(label)
                visited.add(label)
            for label in by_label:
                visit(label)
            if len(json.dumps(plan).encode("utf-8")) > self.MAX_BYTES:
                raise ValueError("Patched plan exceeds wire size")
            return self._save(conversation_id, turn_id, plan)

    def _digest(self, paths):
        entries = []
        total_bytes = 0
        for path in paths:
            try:
                content = self.fs.read(path)
                total_bytes += len(content.content)
                if total_bytes > 8 * 1024 * 1024:
                    raise ValueError("Verification scope exceeds 8 MiB; narrow concrete paths")
                digest = content.sha256
            except FileNotFoundError:
                digest = None
            entries.append((path, digest))
        return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()

    def _task(self, plan, task_id):
        if not plan:
            raise ValueError("No task plan for this turn")
        for task in plan["tasks"]:
            if task["task_id"] == task_id:
                return task
        raise ValueError("Task does not belong to this turn")

    def _next_snapshot(self, conversation_id, turn_id):
        """Ready view over the immutable snapshot; copy-on-write on change.

        Transitions are first simulated read-only against the snapshot, so
        an unchanged round performs no copy and no save. Only a real
        transition materializes a writable plan and persists it.
        """
        with self._lock:
            plan = self._plan_snapshot(conversation_id, turn_id)
            if not plan:
                return {"plan": None, "ready": []}
            updates = {}
            reports = []
            status = {t["local_id"]: t["status"] for t in plan["tasks"]}
            for task in plan["tasks"]:
                if task["status"] == "VERIFIED" and task["verified_digest"] != self._digest(
                    task["paths"]
                ):
                    updates[task["task_id"]] = {
                        "status": "PENDING", "checks": {}, "verified_digest": None,
                    }
                    status[task["local_id"]] = "PENDING"
                if task["child_id"] and self.children is not None and task["status"] == "RUNNING":
                    child = self.children.repo.get(task["child_id"])
                    if child and child.state in {"COMPLETED", "FAILED", "CANCELLED", "TIMED_OUT"}:
                        new_status = "EXECUTED" if child.state == "COMPLETED" else "BLOCKED"
                        updates.setdefault(task["task_id"], {})["status"] = new_status
                        status[task["local_id"]] = new_status
                        reports.append((task, child))
            # Invalid evidence also invalidates already-verified dependants.
            for _ in range(len(plan["tasks"])):
                valid = {label for label, value in status.items() if value == "VERIFIED"}
                stale = [
                    t for t in plan["tasks"]
                    if status[t["local_id"]] == "VERIFIED"
                    and not set(t["depends_on"]) <= valid
                ]
                if not stale:
                    break
                for task in stale:
                    updates[task["task_id"]] = {
                        "status": "PENDING", "checks": {}, "verified_digest": None,
                    }
                    status[task["local_id"]] = "PENDING"
            if updates:
                writable = self._copy_plan(plan)
                for task in writable["tasks"]:
                    if task["task_id"] in updates:
                        task.update(updates[task["task_id"]])
                for task, child in reports:
                    report = SubagentReport(
                        task["task_id"],
                        child.id,
                        child.state,
                        artifacts=(child.result_artifact_id,)
                        if child.result_artifact_id
                        else (),
                        blockers=(str(child.error),) if child.error else (),
                    )
                    self.ledger.append_event(
                        conversation_id,
                        "SubagentReport",
                        report.to_mapping(),
                        turn_id=turn_id,
                        source="task-plan",
                        event_id=f"task-report:{task['task_id']}:{child.id}",
                    )
                self._save(conversation_id, turn_id, writable)
                plan = self._plan_snapshot(conversation_id, turn_id)
            done = {t["local_id"] for t in plan["tasks"] if t["status"] == "VERIFIED"}
            ready = [
                t["task_id"]
                for t in plan["tasks"]
                if t["status"] in {"PENDING", "EXECUTED"} and set(t["depends_on"]) <= done
            ]
            return {"plan": plan, "ready": ready}

    def next(self, conversation_id, turn_id):
        view = self._next_snapshot(conversation_id, turn_id)
        # Public boundary: hand out a copy, keep the snapshot host-owned.
        return {"plan": self._copy_plan(view["plan"]), "ready": view["ready"]}

    def prepare_dispatch(self, conversation_id, turn_id, args, security_context):
        view = self._next_snapshot(conversation_id, turn_id)
        task = self._task(view["plan"], args.get("task_id"))
        if task["task_id"] not in view["ready"] or task["status"] != "PENDING":
            raise ValueError("Task is not ready for delegation")
        if security_context.principal_type == "CHILD":
            raise PermissionError("Leaf workers cannot delegate")
        default_tools = (["read_file", "search", "write_file", "apply_patch"]
                         if task["role"] == "IMPLEMENT" else ["read_file", "search"])
        tools = self._strings(args.get("enabled_tools", default_tools), "enabled_tools")
        return {
            "name": task["local_id"],
            "task": task["title"],
            "allowed_paths": list(task["paths"]),
            "enabled_tools": tools,
            "token_budget": args.get("token_budget", 2048),
            "timeout_seconds": args.get("timeout_seconds", 120),
            "plan_task_id": task["task_id"],
            "agent_role": task["role"],
        }

    def bind_child(self, conversation_id, turn_id, task_id, child_id):
        with self._lock:
            plan = self._plan_for_write(conversation_id, turn_id)
            task = self._task(plan, task_id)
            child = self.children.repo.get(child_id) if self.children is not None else None
            if (
                child is None
                or child.parent_conversation_id != conversation_id
                or child.parent_turn_id != turn_id
            ):
                raise PermissionError("Child lineage does not match task ownership")
            if task["child_id"]:
                raise ValueError("Task already has a delegated attempt")
            task.update(child_id=child_id, status="RUNNING")
            self._save(conversation_id, turn_id, plan)

    def registered_check(self, conversation_id, turn_id, name, args):
        """Match exact host-registered argv, never command-name heuristics."""
        if name != "run_command" or args.get("cwd") not in {None, "", ".", str(self.root)}:
            return []
        plan = self._plan_snapshot(conversation_id, turn_id)
        bindings = []
        for task in (plan or {}).get("tasks", []):
            available = VerificationOrchestrator(self.root)._plan(task["paths"], True)
            for step in available:
                if step.name in task["check_ids"] and args.get("argv") == step.argv:
                    bindings.append((task["task_id"], step.name, self._digest(task["paths"])))
        return bindings

    def record_check(self, conversation_id, turn_id, bindings, result):
        if result.requires_approval or not bindings:
            return
        with self._lock:
            plan = self._plan_for_write(conversation_id, turn_id)
            metadata = result.metadata or {}
            ok = bool(
                result.success
                and metadata.get("returncode") == 0
                and not metadata.get("timed_out")
                and not metadata.get("cancelled")
            )
            for task_id, check_id, digest in bindings:
                task = self._task(plan, task_id)
                task["checks"][check_id] = {
                    "status": "PASS" if ok else "FAIL",
                    "digest": digest,
                    "returncode": metadata.get("returncode"),
                }
            self._save(conversation_id, turn_id, plan)

    def verification_steps(self, conversation_id, turn_id, task_id, security_context):
        view = self._next_snapshot(conversation_id, turn_id)
        task = self._task(view["plan"], task_id)
        if task_id not in view["ready"]:
            raise ValueError("Task dependencies or child execution are pending")
        if task["attempts"] >= self.max_iterations:
            raise ValueError("Task verification exhausted its configured attempts")
        for path in task["paths"]:
            security_context.assert_path_allowed(path)
        verifier = VerificationOrchestrator(self.root)
        available = {s.name: s for s in verifier._plan(task["paths"], True)}
        missing = set(task["check_ids"]) - available.keys()
        if missing:
            raise ValueError("Required checks unavailable: " + ", ".join(sorted(missing)))
        return task, [available[c] for c in task["check_ids"]], self._digest(task["paths"])

    def record_verification(self, conversation_id, turn_id, task_id, digest, checks, ok):
        with self._lock:
            plan = self._plan_for_write(conversation_id, turn_id)
            task = self._task(plan, task_id)
            fresh = digest == self._digest(task["paths"])
            ok = ok and all(
                checks.get(c, {}).get("status") == "PASS" and checks[c].get("digest") == digest
                for c in task["check_ids"]
            )
            task["attempts"] += 1
            task["checks"] = checks
            task["status"] = (
                "VERIFIED"
                if ok and fresh
                else ("BLOCKED" if task["attempts"] >= self.max_iterations else "PENDING")
            )
            task["verified_digest"] = digest if ok and fresh else None
            return self._save(conversation_id, turn_id, plan)

    def observe_tool(
        self, conversation_id, turn_id, execution_id, name, args, result, mutating, discovery
    ):
        if self.ledger is None or getattr(result, "requires_approval", False):
            return
        if self.ledger.event_by_id(f"host-evidence:{execution_id}") is not None:
            return
        metadata = dict(getattr(result, "metadata", {}) or {})
        report = metadata.get("verification") or {}
        from kitt.domain.tool_effects import is_file_mutation

        authoritative_verification = (
            is_file_mutation(name, args) or args.get("operation") == "plan.verify"
        )
        verified = bool(
            authoritative_verification
            and report.get("ok")
            and report.get("status") in {"PASS", "NOT_APPLICABLE"}
        )
        inner = args.get("arguments", {}) if name == "kitt_runtime" else args
        paths = list(metadata.get("changed_paths") or [])
        if not paths and isinstance(inner, dict) and inner.get("path"):
            paths = [str(inner["path"])]
        self.ledger.append_event(
            conversation_id,
            "HostToolEvidence",
            {
                "execution_id": execution_id,
                "operation": args.get("operation", name),
                "success": bool(result.success),
                "mutating": bool(mutating),
                "discovery": bool(discovery and result.success),
                "verified": verified,
                "paths": paths,
                "verification_paths": list(report.get("checked_paths") or paths),
                "workspace_verified": bool(verified and report.get("workspace_verified")),
                "returncode": metadata.get("returncode"),
                "timed_out": bool(metadata.get("timed_out")),
                "cancelled": bool(metadata.get("cancelled")),
            },
            turn_id=turn_id,
            source="host-execution",
            event_id=f"host-evidence:{execution_id}",
        )
        if mutating and not metadata.get("post_edit_rolled_back"):
            with self._lock:
                plan = self._plan_for_write(conversation_id, turn_id)
                if plan:
                    for task in plan["tasks"]:
                        if task["status"] == "VERIFIED":
                            task.update(status="PENDING", checks={}, verified_digest=None)
                    self._save(conversation_id, turn_id, plan)

    def host_state(self, conversation_id, turn_id):
        count = mutations = verified = 0
        discovery = validation = False
        pending_paths = set()
        opaque_effects = False
        for event in self._events(conversation_id, turn_id):
            if event.event_type != "HostToolEvidence":
                continue
            fact = event.payload
            count += 1
            discovery |= fact["discovery"]
            if fact["mutating"]:
                mutations += 1
                paths = fact.get("paths", [])
                pending_paths.update(paths)
                opaque_effects |= not bool(paths)
            if fact["verified"]:
                validation = True
                pending_paths.difference_update(fact.get("verification_paths", []))
                if fact.get("workspace_verified"):
                    pending_paths.clear()
                    opaque_effects = False
                if not pending_paths and not opaque_effects:
                    verified = mutations
        view = self._next_snapshot(conversation_id, turn_id)
        complete = verified == mutations
        if view["plan"]:
            complete &= all(t["status"] == "VERIFIED" for t in view["plan"]["tasks"])
        if self.children is not None:
            complete &= not any(
                c.parent_turn_id == turn_id
                and c.state in {"CREATED", "QUEUED", "RUNNING", "WAITING_APPROVAL"}
                for c in self.children.repo.list(conversation_id, limit=100)
            )
        return HostExecutionState(
            conversation_id,
            turn_id,
            count,
            mutations,
            verified,
            discovery,
            validation,
            bool(complete),
        ).to_mapping()

    def verification_snapshot(self, conversation_id, turn_id, *, host_execution=None, _plan=_UNSET):
        """Project verification obligations from existing host-owned execution facts."""
        host = dict(host_execution or self.host_state(conversation_id, turn_id))
        plan = self._plan_snapshot(conversation_id, turn_id) if _plan is self._UNSET else _plan
        obligations = []

        mutation_count = int(host.get("mutation_count") or 0)
        verified_mutations = int(host.get("verified_mutation_count") or 0)
        if mutation_count:
            mutation_status = "VERIFIED" if verified_mutations == mutation_count else "OPEN"
            obligations.append(
                {
                    "id": "mutations-verified",
                    "title": "Every workspace mutation has current host verification",
                    "status": mutation_status,
                    "authority": "host-execution",
                    "evidence": {
                        "mutation_count": mutation_count,
                        "verified_mutation_count": verified_mutations,
                    },
                    "required_next_evidence": (
                        None
                        if mutation_status == "VERIFIED"
                        else "Run a registered verification that covers every pending mutation path."
                    ),
                }
            )

        for task in (plan or {}).get("tasks", []):
            task_status = str(task.get("status") or "PENDING").upper()
            status = (
                "VERIFIED"
                if task_status == "VERIFIED"
                else "BLOCKED"
                if task_status == "BLOCKED"
                else "OPEN"
            )
            checks = task.get("checks") if isinstance(task.get("checks"), dict) else {}
            obligations.append(
                {
                    "id": f"task:{task.get('task_id')}",
                    "title": str(task.get("title") or task.get("local_id") or "Task")[:1000],
                    "status": status,
                    "authority": "task-plan",
                    "evidence": {
                        "task_status": task_status,
                        "attempts": int(task.get("attempts") or 0),
                        "check_statuses": {
                            str(name): str((value or {}).get("status") or "UNKNOWN")
                            for name, value in checks.items()
                            if isinstance(value, dict)
                        },
                        "verified_digest": task.get("verified_digest"),
                    },
                    "required_next_evidence": (
                        None
                        if status == "VERIFIED"
                        else "Verify the task against its current declared paths and registered checks."
                    ),
                }
            )

        active_children = []
        if self.children is not None:
            active_children = [
                child.id
                for child in self.children.repo.list(conversation_id, limit=100)
                if child.parent_turn_id == turn_id
                and child.state in {"CREATED", "QUEUED", "RUNNING", "WAITING_APPROVAL"}
            ]
        if active_children:
            obligations.append(
                {
                    "id": "children-settled",
                    "title": "All delegated work has reached a terminal state",
                    "status": "OPEN",
                    "authority": "child-lifecycle",
                    "evidence": {"active_child_count": len(active_children)},
                    "required_next_evidence": "Wait for or cancel active child work before completion.",
                }
            )

        if not obligations and not bool(host.get("completion_ready", False)):
            obligations.append(
                {
                    "id": "host-completion",
                    "title": "Host completion preconditions are satisfied",
                    "status": "OPEN",
                    "authority": "host-execution",
                    "evidence": {},
                    "required_next_evidence": "Resolve the remaining host-owned completion precondition.",
                }
            )

        unknowns = [
            {
                "id": f"unknown:{item['id']}",
                "obligation_id": item["id"],
                "reason": (
                    "required verification is blocked"
                    if item["status"] == "BLOCKED"
                    else "required verification has not been observed"
                ),
                "required_next_evidence": item.get("required_next_evidence"),
            }
            for item in obligations
            if item["status"] != "VERIFIED"
        ]
        status = (
            "BLOCKED"
            if any(item["status"] == "BLOCKED" for item in obligations)
            else "OPEN"
            if unknowns or not bool(host.get("completion_ready", False))
            else "READY"
        )
        return {
            "schema_version": 1,
            "status": status,
            "obligations": obligations,
            "residual_unknowns": unknowns,
        }

    def context(self, envelope, conversation_id, turn_id):
        if self.ledger is None:
            raise RuntimeError("Agent loop requires durable host evidence")
        result = dict(envelope or {"schema_version": 1, "epoch": turn_id, "segments": []})
        result["segments"] = [
            s for s in result["segments"] if s.get("id") != "host-execution-state"
        ]
        host_execution = self.host_state(conversation_id, turn_id)
        # One immutable snapshot per round: reattached only when the digest
        # of host state + plan + verification changes (checked below).
        plan = self._plan_snapshot(conversation_id, turn_id)
        body = {
            "host_execution": host_execution,
            "task_plan": plan,
            "verification": self.verification_snapshot(
                conversation_id,
                turn_id,
                host_execution=host_execution,
                _plan=plan,
            ),
        }
        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        previous = next((s for s in (envelope or {}).get("segments", [])
                         if s.get("id") == "host-execution-state"), None)
        if previous is not None and previous.get("provenance_digest") == digest:
            return envelope
        result["segments"].append(
            {
                "id": "host-execution-state",
                "kind": "OUTPUT_CONTRACT",
                "source": "host-execution",
                "trust": "TRUSTED",
                "stability": "TURN",
                "priority": 100,
                "sensitivity": "PRIVATE",
                "recovery": "EXACT",
                "cache_region": "LIVE_ZONE",
                "lifecycle": "turn",
                "provenance_digest": digest,
                "token_cost": len(json.dumps(body)) // 4 + 1,
                "body_ref": body,
            }
        )
        return result
