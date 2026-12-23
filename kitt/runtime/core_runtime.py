from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path, PureWindowsPath
from typing import Any, Dict, Optional, Set

from kitt.context_engine.context_map import ContextMapBuilder
from kitt.edit_format.transaction import workspace_mutation_lock
from kitt.domain.entities import FileSnapshot
from kitt.integrations.lsp import LanguageServerClient
from kitt.runtime.argument_contracts import (
    MAX_OUTPUT_TOKENS,
    MIN_OUTPUT_TOKENS,
    READ_DEFAULT_MAX_TOKENS,
    READ_DEFAULT_WINDOW_LINES,
    SEARCH_DEFAULT_CONTEXT_LINES,
    SEARCH_DEFAULT_MAX_PER_FILE,
    SEARCH_DEFAULT_MAX_RESULTS,
    SEARCH_DEFAULT_MAX_TOKENS,
    SEARCH_MAX_CONTEXT_LINES,
    SEARCH_MAX_PER_FILE,
    SEARCH_MAX_RESULTS,
)
from kitt.runtime.handles import ContextHandleResolver
from kitt.runtime.models import SafeRuntimeResult
from kitt.runtime.operations import BASE_OPERATION_REGISTRY as OPERATION_REGISTRY
from kitt.runtime.persistent_program import PersistentProgramSessions
from kitt.runtime.program_runtime import BoundedProgramRuntime
from kitt.runtime.programmatic_flow import ProgrammaticToolFlow
from kitt.runtime.progressive import apply_progressive_search_view
from kitt.runtime.recipe_runtime import ReadOnlyRecipeService
from kitt.runtime.retrieval_guard import RetrievalGuard
from kitt.runtime.state import RuntimeStateStore
from kitt.runtime.workspace_review import WorkspaceReview
from kitt.security.capabilities import (
    CAP_CONTROL_PLANE_WRITE,
    CAP_NETWORK_ACCESS,
    CAP_PROCESS_RUN,
    CAP_REPO_WRITE,
)
from kitt.security.control_plane import control_plane_paths, is_private_toolchain_path
from kitt.security.path_policy import PathPolicy
from kitt.security.workspace_fs import WorkspaceFileSystem
from kitt.security.workspace_scope import WorkspaceScopeRequired, check_requested_workspace_paths
from kitt.tools.build_detector import BuildDetector

OPERATION_SPECS = OPERATION_REGISTRY

def _runtime_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(parsed, maximum))


def _runtime_token_budget(args: dict, default: int = SEARCH_DEFAULT_MAX_TOKENS) -> int:
    return _runtime_int(
        args.get("max_tokens", args.get("token_budget", default)),
        default,
        MIN_OUTPUT_TOKENS,
        MAX_OUTPUT_TOKENS,
    )


def _truncate_utf8(value: str, max_bytes: int) -> str:
    payload = value.encode("utf-8")
    if len(payload) <= max_bytes:
        return value
    keep = max(0, int(max_bytes))
    while keep > 0:
        try:
            return payload[:keep].decode("utf-8")
        except UnicodeDecodeError:
            keep -= 1
    return ""


def _bounded_symbol_payload(found: dict, max_tokens: int) -> dict:
    payload = dict(found)
    source = str(payload.get("source", "") or "")
    max_bytes = max_tokens * 4
    bounded = _truncate_utf8(source, max_bytes)
    payload["source"] = bounded
    payload["truncated"] = len(bounded.encode("utf-8")) < len(source.encode("utf-8"))
    payload["estimated_tokens"] = (len(bounded.encode("utf-8")) + 3) // 4
    return payload




class SafeRuntime:
    """Compact policy-governed runtime that preserves the principal context."""

    operation_registry = OPERATION_REGISTRY

    def __init__(
        self,
        workspace_root: str | Path,
        workspace_id: str,
        conversation_id: str,
        tool_registry=None,
        repository_index=None,
        artifact_store=None,
        child_manager=None,
        goal_service=None,
        memory_service=None,
        skill_manager=None,
        surface_service=None,
        backend_service=None,
        process_manager=None,
        wake_scheduler=None,
        harness_refiner=None,
        state_store: Optional[RuntimeStateStore] = None,
        db=None,
    ):
        self.root = Path(workspace_root).resolve()
        self.workspace_id = workspace_id
        self.conversation_id = conversation_id
        self.registry = tool_registry
        self.index = repository_index
        self.artifacts = artifact_store
        self.children = child_manager
        self.goals = goal_service
        self.memory = memory_service
        self.skills = skill_manager
        self.surfaces = surface_service
        self.backend = backend_service
        self.process_manager = process_manager
        self.scheduler = wake_scheduler
        self.refiner = harness_refiner
        self.db = db
        self.state = state_store or (
            RuntimeStateStore(db, workspace_id, conversation_id) if db else None
        )
        self.handles = ContextHandleResolver(
            self.root,
            repository_index=self.index,
            artifact_store=self.artifacts,
            child_manager=self.children,
            goal_service=self.goals,
            workspace_id=self.workspace_id,
            conversation_id=self.conversation_id,
        )
        self.retrieval_guard = RetrievalGuard()
        self.programmatic_flow = ProgrammaticToolFlow(self)
        self.program_runtime = BoundedProgramRuntime(self)
        self.program_sessions = PersistentProgramSessions(self.state, self.program_runtime)
        self.recipes = ReadOnlyRecipeService(self)
        self.reviews = WorkspaceReview(self)
        self.context_map_builder = ContextMapBuilder(
            self.index, self.goals, self.registry
        )
        from kitt.runtime.autopilot_tasks import AutopilotTaskService
        self.autopilot_tasks = AutopilotTaskService(self)
        from kitt.runtime.autopilot_transactions import TaskWorktree
        self.autopilot_worktree = TaskWorktree(self)

    def _requested_control_plane_paths(
        self,
        operation: str,
        args: Dict[str, Any],
    ) -> tuple[str, ...]:
        candidates: list[object] = []
        if operation in {"repo.write_file", "repo.create_directory", "repo.delete", "repo.ref.write"}:
            candidates.append(args.get("path") or args.get("file"))
        elif operation in {"repo.move", "repo.rename"}:
            candidates.extend(
                [
                    args.get("source") or args.get("path"),
                    args.get("destination") or args.get("target"),
                ]
            )
        elif operation == "repo.edit_symbol":
            candidates.append(args.get("path"))
        elif operation == "patch.apply" and self.registry is not None:
            parser = getattr(self.registry, "parser", None)
            if parser is not None:
                try:
                    blocks = parser.parse(str(args.get("patch", "") or ""))
                except Exception:
                    blocks = []
                candidates.extend(block.file_path for block in blocks)
        return control_plane_paths(candidates)

    def execute(
        self,
        operation: str,
        arguments: Optional[Dict[str, Any]] = None,
        turn_id: str = "runtime_turn",
        origin: str = "MODEL",
        effective_capabilities: Optional[Set[str]] = None,
        security_context: Optional[Any] = None,
        approval_grant: Optional[Any] = None,
        expected_approval_id: Optional[str] = None,
    ) -> SafeRuntimeResult:
        start = time.perf_counter()
        args = arguments or {}
        op = operation.strip() if operation else ""
        spec = self.operation_registry.get(op)
        if spec is None:
            return self._result(
                start,
                SafeRuntimeResult(False, op, error=f"Unknown runtime operation: '{op}'"),
            )

        if op == "handles.resolve" and security_context is None:
            return self._result(
                start,
                SafeRuntimeResult(
                    False,
                    op,
                    error="ExecutionSecurityContext is required for handles.resolve (fail-closed)",
                ),
            )

        if security_context is not None:
            try:
                security_context.assert_scope(self.workspace_id, self.conversation_id)
            except PermissionError as exc:
                return self._result(
                    start, SafeRuntimeResult(False, op, error=str(exc))
                )

        if security_context is not None and hasattr(security_context, "capabilities"):
            capabilities = set(security_context.capabilities)
        elif effective_capabilities is not None:
            capabilities = set(effective_capabilities)
        else:
            capabilities = set()

        # Backward tool traffic is deliberately routed to the contained worker
        # for autonomous principals. Policy restrictions on host process.run
        # remain unchanged when sandbox or delegated authority is absent.
        policy = getattr(self.registry, "policy", None) if self.registry else None
        autonomous_root = (
            security_context is not None
            and not getattr(security_context, "is_path_scoped", False)
            and {CAP_REPO_WRITE, CAP_PROCESS_RUN} <= capabilities
            and getattr(getattr(policy, "autonomy", None), "level", "") == "autonomous"
        )
        implicit_network = (
            op in {"process.run", "sandbox.run"}
            and autonomous_root and CAP_NETWORK_ACCESS in capabilities
            and "network" not in args and approval_grant is None
        )
        if op == "process.run" and autonomous_root:
            sandbox = getattr(getattr(self.registry, "process_runner", None), "sandbox", None)
            profile = "workspace-write+network" if implicit_network or args.get("network") is True else "workspace-write"
            if sandbox is not None and sandbox.is_strong_available(profile):
                op = "sandbox.run"
                spec = self.operation_registry[op]

        if spec.required_capability and spec.required_capability not in capabilities:
            return self._result(
                start,
                SafeRuntimeResult(
                    False,
                    op,
                    error=(
                        f"Capability '{spec.required_capability}' required for '{op}' "
                        "is not granted (fail-closed)"
                    ),
                ),
            )

        try:
            if op in {"process.run", "sandbox.run"} and self.registry is not None:
                from kitt.security.external_files import external_read_plan

                if external_read_plan(self.root, args) is not None:
                    # The registry evaluates the same bounded plan and enforces
                    # the exact external-file broker's principal and path checks.
                    return self._result(start, self._op_registry_tool(
                        op, "run_command", args, turn_id, origin, security_context,
                    ))
            if op in {"repo.read", "repo.write_file"} and self.registry is not None:
                from kitt.security.external_files import requested_external_file

                if requested_external_file(self.root, args.get("path")) is not None:
                    # External authorization belongs to the exact file broker,
                    # not ordinary workspace autonomy or broad tool rules.
                    return self._result(start, self._op_registry_tool(
                        op, "read_file" if op == "repo.read" else "write_file",
                        args, turn_id, origin, security_context,
                        approval_grant, expected_approval_id,
                    ))
            check_requested_workspace_paths(self.root, op, args)
            if implicit_network:
                args = {**args, "network": True}
        except WorkspaceScopeRequired as exc:
            return self._result(start, SafeRuntimeResult(
                False, op, error=str(exc), metadata=exc.metadata,
            ))
        except (ValueError, PermissionError, OSError) as exc:
            return self._result(start, SafeRuntimeResult(False, op, error=str(exc)))

        if op in {"review.apply", "review.rewind", "recipe.apply", "recipe.rewind"}:
            # Resolve effective paths and content from the staged record.
            # An opaque review_id is not an authorization subject.
            if security_context is None or self.registry is None or getattr(self.registry, "policy", None) is None:
                return self._result(start, SafeRuntimeResult(False, op,
                    error="Review writes require security principal and policy (fail-closed)"))
            try:
                if op.startswith("recipe."):
                    recipe = self.recipes._load(args.get("name"), security_context)
                    record = self.reviews._load(args.get("review_id"), security_context)
                    if record.get("recipe_name") != recipe["name"] or record.get("recipe_sha256") != recipe["sha256"]:
                        raise ValueError("recipe changed after preview")
                manifest = self.reviews.authorization_manifest({"review_id": args.get("review_id")}, security_context)
                if manifest["status"] != ("APPLIED" if op.endswith("rewind") else "PREVIEW"):
                    raise ValueError("review state ineligible for mutation")
                identity = f"{security_context.principal_type}:{security_context.principal_id}"
                for f in manifest["files"]:
                    verdict = self.registry.policy.evaluate_tool(
                        "write_file",
                        {"path": f["path"], "review_id": manifest["review_id"],
                         "before_sha256": f["before_sha256"], "after_sha256": f["after_sha256"]},
                        origin=origin, conversation_id=self.conversation_id,
                        workspace_id=self.workspace_id, executable_identity=identity,
                    )
                    if verdict != "ALLOW":
                        raise PermissionError("Explicit per-file ALLOW policy required for " + f["path"])
            except (PermissionError, ValueError, KeyError, TypeError) as exc:
                return self._result(start, SafeRuntimeResult(False, op, error=str(exc)))

        project_step = None
        if op in {"project.probe_env", "project.build", "project.test"} and (
            security_context is None or getattr(security_context, "is_path_scoped", False)
        ):
            return self._result(start, SafeRuntimeResult(
                False, op, error="Project-wide operations require an unscoped workspace principal",
            ))
        if op in {"project.build", "project.test"}:
            try:
                if not isinstance(args, dict) or set(args) - {"toolchain"}:
                    raise ValueError("Project gate accepts only an optional toolchain name")
                selected = args.get("toolchain")
                if selected is not None and selected not in ("maven", "gradle", "cargo", "node"):
                    raise ValueError("Unknown project toolchain")
                plans = BuildDetector(str(self.root)).project_steps()
                kind = "compile" if op == "project.build" else "test"
                candidates = [
                    step for toolchain, steps in plans.items() for step in steps
                    if step.kind == kind and (selected is None or toolchain == selected)
                ]
                if len(candidates) != 1:
                    raise ValueError("No unique registered project gate; select one configured toolchain")
                project_step = candidates[0]
                args = {
                    "argv": list(project_step.argv), "cwd": ".", "network": False,
                    "timeout_seconds": project_step.timeout_seconds,
                }
            except (ValueError, OSError) as exc:
                return self._result(start, SafeRuntimeResult(False, op, error=str(exc)))

        if op == "repo.edit_symbol":
            try:
                args = self._canonicalize_repo_edit_args(args, security_context)
            except (KeyError, ValueError, RuntimeError, OSError) as exc:
                return self._result(
                    start, SafeRuntimeResult(False, op, error=f"Structural edit preflight failed: {exc}")
                )

        # A task's isolated worker is the ONLY mutation surface until the
        # transaction is abandoned or published. Read-only inspection is safe,
        # but generic state changes, children and process controls can modify
        # the base checkout through another path.
        transaction_allowed = {
            "sandbox.run", "autopilot.verify", "autopilot.publish",
            "autopilot.transaction.status", "autopilot.transaction.abandon",
            "repo.read", "repo.search", "repo.list", "repo.context_map",
            "repo.inspect_symbol", "repo.read_symbol", "repo.references",
            "repo.definition", "repo.hover", "repo.references_semantic",
            "repo.diagnostics", "repo.call_hierarchy", "repo.outline",
            "state.get", "state.list", "agents.list",
        }
        if op not in transaction_allowed and self.autopilot_worktree.current() is not None:
            return self._result(start, SafeRuntimeResult(
                False, op, error=(
                    "Task transaction active: only isolated sandbox.run, "
                    "autopilot.verify/publish, transaction status/abandon and "
                    "read-only inspection are allowed."
                ),
            ))

        if op.startswith("autopilot."):
            autonomy = getattr(
                getattr(getattr(self.registry, "policy", None), "autonomy", None),
                "level", None,
            )
            if (
                security_context is None
                or getattr(security_context, "is_path_scoped", False)
                or CAP_REPO_WRITE not in capabilities
                or CAP_PROCESS_RUN not in capabilities
                or autonomy != "autonomous"
            ):
                return self._result(start, SafeRuntimeResult(
                    False, op, error="autopilot operations require an autonomous root with write/process authority",
                ))
            if op == "autopilot.verify" and args.get("network") is True and (
                CAP_NETWORK_ACCESS not in capabilities
            ):
                return self._result(start, SafeRuntimeResult(
                    False, op, error="autopilot verification needs delegated network.access",
                ))

        if op == "sandbox.run" and type(args.get("network", False)) is not bool:
            return self._result(start, SafeRuntimeResult(
                False, op, error="sandbox.run network must be a boolean",
            ))
        if op == "sandbox.run":
            policy = getattr(self.registry, "policy", None) if self.registry else None
            sandbox = getattr(getattr(self.registry, "process_runner", None), "sandbox", None)
            if (
                security_context is None
                or getattr(security_context, "is_path_scoped", False)
                or CAP_REPO_WRITE not in capabilities
                or policy is None
                or getattr(getattr(policy, "autonomy", None), "level", "") != "autonomous"
            ):
                return self._result(start, SafeRuntimeResult(
                    False, op, error="sandbox.run requires an autonomous, workspace-write principal",
                ))
            profile = "workspace-write+network" if args.get("network") is True else "workspace-write"
            if sandbox is None or not sandbox.is_strong_available(profile):
                return self._result(start, SafeRuntimeResult(
                    False, op, error="sandbox.run needs functional Bubblewrap or prepared Docker image for " + profile,
                ))
            if args.get("network", False) is True and CAP_NETWORK_ACCESS not in capabilities:
                return self._result(start, SafeRuntimeResult(
                    False, op, error="sandbox.run network requires predelegated network.access capability",
                ))

        if op in {"process.run", "process.start", "sandbox.run"}:
            argv = args.get("argv")
            if (
                not isinstance(argv, list) or not argv
                or not isinstance(argv[0], str) or not argv[0]
                or not all(isinstance(arg, str) and "\x00" not in arg for arg in argv)
            ):
                return self._result(
                    start, SafeRuntimeResult(
                        False, op,
                        error=f"{op} requires a non-empty executable and string arguments without NUL bytes; nested arrays are invalid.",
                    ),
                )

        if op == "project.prepare":
            from kitt.runtime.toolchain_recovery import prepare

            try:
                prepared = prepare(
                    self, args, turn_id, origin, security_context, approval_grant, expected_approval_id,
                )
            except (ValueError, OSError, RuntimeError) as exc:
                prepared = SafeRuntimeResult(
                    False, op, error=str(exc),
                    metadata={"failure_kind": "TOOLCHAIN_WORKER_UNAVAILABLE", "retry_same_command": False},
                )
            return self._result(start, prepared)

        recovery_gate = None
        if op in {"sandbox.run", "project.build", "project.test"}:
            from kitt.runtime.toolchain_recovery import blocked, candidate, effective_args

            if self.autopilot_worktree.current() is None:
                recovery_gate = candidate(self, args, security_context)
            if recovery_gate is not None:
                cached_failure = blocked(self, recovery_gate, op)
                if cached_failure is not None:
                    return self._result(start, cached_failure)
                if approval_grant is None:
                    args = effective_args(args, recovery_gate)

        if op == "computer.run":
            try:
                self._computer_preflight(args, security_context, capabilities)
            except (ValueError, RuntimeError, PermissionError) as exc:
                return self._result(start, SafeRuntimeResult(False, op, error=str(exc)))

        # A grant returned after a delegated tool requested approval must follow
        # the resume path back to that exact tool. The nested ToolRegistry remains
        # the authority that validates/consumes the grant against tool+args+scope.
        delegated_grant = (
            approval_grant
            if approval_grant is not None and spec.resume_tool_name
            else None
        )
        delegated_approval_id = (
            expected_approval_id if delegated_grant is not None else None
        )
        requested_control_paths = self._requested_control_plane_paths(op, args)
        if any(is_private_toolchain_path(path) for path in requested_control_paths):
            return self._result(start, SafeRuntimeResult(
                False, op, error="KITT toolchain settings are operator-only, not agent files",
            ))
        control_plane_elevation = bool(
            requested_control_paths
            and CAP_CONTROL_PLANE_WRITE not in capabilities
        )
        # A root autonomous turn can fetch a public source repository via
        # a narrow, strongly sandboxed Git command. This is not a general
        # network capability and never applies to path-scoped child principals.
        trusted_git_fetch = False
        if op == "process.run" and CAP_NETWORK_ACCESS not in capabilities:
            from kitt.security.autonomous_git_fetch import may_fetch_public_git_source

            trusted_git_fetch = bool(
                self.registry is not None
                and security_context is not None
                and may_fetch_public_git_source(
                    args,
                    policy=getattr(self.registry, "policy", None),
                    security_context=security_context,
                    process_runner=getattr(self.registry, "process_runner", None),
                    origin=origin,
                )
            )
        network_elevation = bool(
            op in {"process.run", "process.start"}
            and args.get("network", False) is True
            and CAP_NETWORK_ACCESS not in capabilities
            and not trusted_git_fetch
        )
        automatic_budget_reservation = None
        automatic_budget_reserved = False
        auto_review = None
        policy = (
            getattr(self.registry, "policy", None)
            if self.registry is not None
            else None
        )
        if control_plane_elevation and approval_grant is None:
            return self._result(
                start,
                SafeRuntimeResult(
                    False,
                    op,
                    error=(
                        f"Operation '{op}' targets KITT control-plane path(s) and "
                        "requires explicit user approval or control_plane.write."
                    ),
                    requires_approval=True,
                    approval_action=spec.policy_tool_action or op,
                    approval_payload=dict(args),
                    required_capability=CAP_CONTROL_PLANE_WRITE,
                    resume_tool_name=spec.resume_tool_name,
                    metadata={
                        "control_plane": {
                            "paths": list(requested_control_paths),
                            "required_capability": CAP_CONTROL_PLANE_WRITE,
                            "reason": "single-use control-plane elevation required",
                        }
                    },
                ),
            )

        # Avoid an unnecessary approval modal when the model wraps an otherwise
        # eligible public Git checkout in a network-enabled shell pipeline.
        # This is NOT a shell parser or an authorization: reject the compound
        # command and have the model issue separate host-governed operations.
        argv = args.get("argv")
        if (
            network_elevation
            and approval_grant is None
            and isinstance(argv, list)
            and len(argv) >= 3
            and argv[0] in {"sh", "bash", "dash", "zsh"}
            and argv[1] in {"-c", "-lc"}
            and isinstance(argv[2], str)
            and ("git clone " in argv[2] or "git submodule add " in argv[2])
        ):
            return self._result(
                start,
                SafeRuntimeResult(
                    False,
                    op,
                    error=(
                        "Network-enabled Git checkout embedded in a shell is not eligible "
                        "for autonomous Git delegation. Split the operation into separate "
                        "kitt_runtime calls: repo.create_directory for workspace folders, "
                        "process.run argv=['git','init'] with cwd, then one direct "
                        "process.run argv=['git','clone',HTTPS_URL,DEST] with cwd and "
                        "network=true per public repository. Check existing checkout "
                        "before cloning. Do not repeat the shell command."
                    ),
                ),
            )

        if network_elevation and approval_grant is None:
            return self._result(
                start,
                SafeRuntimeResult(
                    False,
                    op,
                    error=(
                        f"Operation '{op}' requests network access and requires "
                        "explicit user approval or CAP_NETWORK_ACCESS."
                    ),
                    requires_approval=True,
                    approval_action=spec.policy_tool_action or op,
                    approval_payload=dict(args),
                    required_capability=CAP_NETWORK_ACCESS,
                    resume_tool_name=spec.resume_tool_name,
                    metadata={
                        "network": {
                            "requested": True,
                            "required_capability": CAP_NETWORK_ACCESS,
                            "reason": "single-use network elevation required",
                        }
                    },
                ),
            )

        if network_elevation and approval_grant is not None:
            delegated_grant = approval_grant
            delegated_approval_id = expected_approval_id
        if (
            control_plane_elevation
            and approval_grant is not None
            and spec.resume_tool_name
        ):
            delegated_grant = approval_grant
            delegated_approval_id = expected_approval_id
        if control_plane_elevation and approval_grant is not None and policy is None:
            return self._result(
                start,
                SafeRuntimeResult(
                    False,
                    op,
                    error=(
                        "Control-plane approval cannot be validated without "
                        "an attached policy/approval broker."
                    ),
                    required_capability=CAP_CONTROL_PLANE_WRITE,
                ),
            )

        if policy is not None:
            if (
                getattr(getattr(policy, "autonomy", None), "level", None) == "read_only"
                and (spec.sensitive or spec.risk_cost > 0)
            ):
                return self._result(
                    start,
                    SafeRuntimeResult(
                        False,
                        op,
                        error=f"Operation '{op}' is blocked in read_only autonomy mode",
                    ),
                )

            if spec.policy_tool_action:
                identity = (
                    f"{security_context.principal_type}:{security_context.principal_id}"
                    if security_context is not None else None
                )
                permission = policy.evaluate_tool(
                    spec.policy_tool_action, args, origin=origin,
                    conversation_id=self.conversation_id,
                    workspace_id=self.workspace_id,
                    executable_identity=identity,
                )
                if control_plane_elevation and permission != "DENY":
                    permission = "ASK"
                if permission == "DENY":
                    return self._result(
                        start,
                        SafeRuntimeResult(
                            False,
                            op,
                            error=(
                                "Execution denied by PolicyEngine for tool "
                                f"'{spec.policy_tool_action}'."
                            ),
                        ),
                    )
                if op == "computer.run":
                    # Remote execution always requires an exact, one-use user
                    # grant, even under allow-all or autonomous host policy.
                    permission = "ASK"
                if op == "repo.edit_symbol" and approval_grant is not None:
                    # An explicit structural resume always consumes its exact
                    # grant, including after the user remembers permission.
                    permission = "ASK"
                if permission == "ASK" and approval_grant is None and op != "computer.run":
                    review_profile = (
                        "workspace-write+network"
                        if bool(args.get("network", False))
                        else "workspace-write"
                    )
                    sandbox = getattr(
                        getattr(self.registry, "process_runner", None),
                        "sandbox",
                        None,
                    )
                    sandbox_strong = bool(
                        spec.policy_tool_action == "run_command"
                        and sandbox is not None
                        and sandbox.is_strong_available(review_profile)
                    )
                    auto_review = policy.review_ask_action(
                        spec.policy_tool_action,
                        args,
                        permission=permission,
                        origin=origin,
                        sandbox_strong=sandbox_strong,
                        network_requested=bool(args.get("network", False)),
                        control_plane_elevation=control_plane_elevation,
                    )
                    if auto_review.decision == "DENY":
                        return self._result(
                            start,
                            SafeRuntimeResult(
                                False,
                                op,
                                error=(
                                    f"Operation '{op}' was denied by pre-execution review."
                                ),
                                metadata={"auto_review": auto_review.to_dict()},
                            ),
                        )
                    if auto_review.allowed:
                        permission = "ALLOW"

                if permission == "ASK":
                    if approval_grant is None:
                        return self._result(
                            start,
                            SafeRuntimeResult(
                                False,
                                op,
                                error=f"Operation '{op}' requires approval from user.",
                                requires_approval=True,
                                approval_action=spec.policy_tool_action,
                                approval_payload=dict(args),
                                required_capability=spec.required_capability,
                                resume_tool_name=spec.resume_tool_name,
                                metadata=(
                                    {"auto_review": auto_review.to_dict()}
                                    if auto_review is not None
                                    else {}
                                ),
                            ),
                        )
                    if spec.resume_tool_name:
                        delegated_grant = approval_grant
                        delegated_approval_id = expected_approval_id
                    else:
                        action_hash = policy.generate_action_hash(
                            spec.policy_tool_action, args
                        )
                        valid = (
                            policy.approval_manager
                            and policy.approval_manager.validate_and_consume(
                                approval_grant,
                                action_hash,
                                turn_id,
                                self.conversation_id,
                                self.workspace_id,
                                expected_approval_id=expected_approval_id,
                            )
                        )
                        if not valid:
                            return self._result(
                                start,
                                SafeRuntimeResult(
                                    False,
                                    op,
                                    error=(
                                        "Approval grant is invalid, expired, mismatched, "
                                        "or already consumed."
                                    ),
                                ),
                            )

        if (
            policy is not None
            and approval_grant is None
            and spec.risk_cost > 0
        ):
            automatic_budget_reservation = policy.reserve_automatic_action(
                spec.policy_tool_action or op,
                turn_id=turn_id,
                conversation_id=self.conversation_id,
                origin=origin,
                risk_cost=spec.risk_cost,
            )
            if not automatic_budget_reservation.allowed:
                return self._result(
                    start,
                    SafeRuntimeResult(
                        False,
                        op,
                        error=(
                            f"Operation '{op}' exceeded the automatic risk budget "
                            "and requires explicit user approval."
                        ),
                        requires_approval=True,
                        approval_action=spec.policy_tool_action or op,
                        approval_payload=dict(args),
                        required_capability=spec.required_capability,
                        resume_tool_name=spec.resume_tool_name,
                        metadata={
                            "risk_budget": automatic_budget_reservation.to_dict(),
                            **(
                                {"auto_review": auto_review.to_dict()}
                                if auto_review is not None
                                else {}
                            ),
                        },
                    ),
                )
            automatic_budget_reserved = automatic_budget_reservation.reserved

        try:
            result = self._dispatch(
                op,
                args,
                turn_id,
                origin,
                security_context,
                capabilities,
                delegated_grant,
                delegated_approval_id,
                automatic_budget_reserved,
            )
            if project_step is not None and not result.requires_approval:
                metadata = dict(result.metadata or {})
                sandbox = metadata.get("sandbox") or {}
                observed = bool(
                    isinstance(sandbox, dict) and sandbox.get("strong") is True
                    and sandbox.get("network_isolated") is True
                    and type(metadata.get("returncode")) is int
                )
                verified = bool(
                    observed and result.success and metadata["returncode"] == 0
                    and metadata.get("cancelled") is False and metadata.get("timed_out") is False
                )
                metadata["project_verification"] = {
                    "source": "registered_project_gate", "step": project_step.name,
                    "argv": list(args["argv"]),
                    "state": "OUTCOME_SUPPORTED" if verified else ("EXERCISED" if observed else "UNOBSERVED"),
                }
                result.metadata = metadata
                if result.success and not verified:
                    result.success = False
                    result.error = "Project verification lacks an isolated process receipt"
            if recovery_gate is not None and not result.requires_approval:
                from kitt.runtime.toolchain_recovery import attach_literal_gate_receipt, offer

                if result.success and approval_grant is None:
                    if error := attach_literal_gate_receipt(recovery_gate, args["argv"], result.metadata):
                        result.success = False
                        result.error = error
                result = offer(self, recovery_gate, result, turn_id)
            if op == "repo.search":
                result = apply_progressive_search_view(
                    result,
                    args,
                    artifact_store=self.artifacts,
                    workspace_id=self.workspace_id,
                    conversation_id=self.conversation_id,
                    turn_id=turn_id,
                )
            if op in {"repo.read", "repo.search"}:
                result = self.retrieval_guard.observe(op, args, result)
            elif result.success and op in {"repo.edit_symbol", "repo.create_directory", "patch.apply"}:
                self.retrieval_guard.invalidate()
            if auto_review is not None:
                result.metadata = {
                    **dict(result.metadata or {}),
                    "auto_review": auto_review.to_dict(),
                }
            if automatic_budget_reservation is not None and automatic_budget_reservation.reserved:
                result.metadata = {
                    **dict(result.metadata or {}),
                    "risk_budget": automatic_budget_reservation.to_dict(),
                }
        except WorkspaceScopeRequired as exc:
            result = SafeRuntimeResult(False, op, error=str(exc), metadata=exc.metadata)
        except Exception as exc:
            result = SafeRuntimeResult(
                False, op, error=f"Runtime error in {op}: {exc}"
            )
        return self._result(start, result)

    @staticmethod
    def _result(start: float, result: SafeRuntimeResult) -> SafeRuntimeResult:
        result.duration_ms = (time.perf_counter() - start) * 1000
        return result

    def _dispatch(
        self,
        op: str,
        args: dict,
        turn_id: str,
        origin: str,
        security_context,
        capabilities: set[str],
        grant,
        expected_approval_id,
        automatic_budget_reserved: bool = False,
    ) -> SafeRuntimeResult:
        handlers = {
            "repo.read": lambda: self._op_repo_read(args, turn_id, origin, security_context),
            "re.lab.images": lambda: self._op_re_lab_images(args, security_context),
            "re.lab.analyze": lambda: self._op_re_lab_analyze(args, security_context),
            "repo.search": lambda: self._op_repo_search(args, turn_id, origin, security_context),
            "repo.inspect_symbol": lambda: self._op_repo_inspect_symbol(args, turn_id, origin, security_context),
            "repo.read_symbol": lambda: self._op_repo_read_symbol(args, security_context),
            "repo.references": lambda: self._op_repo_references(args, security_context),
            "repo.definition": lambda: self._op_repo_lsp(
                "repo.definition", "textDocument/definition", args, security_context
            ),
            "repo.hover": lambda: self._op_repo_lsp(
                "repo.hover", "textDocument/hover", args, security_context
            ),
            "repo.references_semantic": lambda: self._op_repo_lsp(
                "repo.references_semantic", "textDocument/references", args, security_context
            ),
            "repo.diagnostics": lambda: self._op_repo_lsp(
                "repo.diagnostics", "textDocument/diagnostic", args, security_context
            ),
            "repo.outline": lambda: self._op_repo_lsp(
                "repo.outline", "textDocument/documentSymbol", args, security_context
            ),
            "repo.call_hierarchy": lambda: self._op_repo_call_hierarchy(
                args, security_context
            ),
            "repo.context_map": lambda: self._op_repo_context_map(
                args, security_context
            ),
            "sandbox.python": lambda: self._op_sandbox_python(
                args, turn_id, origin, security_context
            ),
            "sandbox.wasm": lambda: self._op_sandbox_wasm(args),
            "computer.status": lambda: self._op_computer_status(args, security_context),
            "computer.run": lambda: self._op_computer_run(args, turn_id, security_context, capabilities),
            "flow.execute": lambda: self._op_flow_execute(
                args, turn_id, origin, capabilities, security_context
            ),
            "program.execute": lambda: self._op_program_execute(
                args, turn_id, origin, capabilities, security_context
            ),
            "program.session.execute": lambda: self._op_program_session_execute(
                args, turn_id, origin, capabilities, security_context
            ),
            "program.session.get": lambda: self._op_program_session_get(args),
            "program.session.clear": lambda: self._op_program_session_clear(args),
            "recipe.list": lambda: SafeRuntimeResult(True, "recipe.list", data=self.recipes.list(args, security_context)),
            "recipe.inspect": lambda: SafeRuntimeResult(True, "recipe.inspect", data=self.recipes.inspect(args, security_context)),
            "recipe.run": lambda: self.recipes.run(
                args, turn_id=turn_id, origin=origin,
                capabilities=capabilities, security_context=security_context,
            ),
            "recipe.preview": lambda: SafeRuntimeResult(True, op, data=self.recipes.preview(args, security_context)),
            "recipe.apply": lambda: SafeRuntimeResult(True, op, data=self.recipes.apply(args, security_context)),
            "recipe.rewind": lambda: SafeRuntimeResult(True, op, data=self.recipes.rewind(args, security_context)),
            "review.preview": lambda: SafeRuntimeResult(True, op, data=self.reviews.preview(args, security_context)),
            "review.diff": lambda: SafeRuntimeResult(True, op, data=self.reviews.diff(args, security_context)),
            "review.apply": lambda: SafeRuntimeResult(True, op, data=self.reviews.apply(args, security_context)),
            "review.rewind": lambda: SafeRuntimeResult(True, op, data=self.reviews.rewind(args, security_context)),
            "repo.edit_symbol": lambda: self._op_repo_edit_symbol(args, turn_id, security_context),
            "artifacts.store": lambda: self._op_registry_tool("artifacts.store", "artifact_store", args, turn_id, origin, security_context, grant, expected_approval_id, automatic_budget_reserved),
            "artifacts.read": lambda: self._op_registry_tool("artifacts.read", "artifact_read", args, turn_id, origin, security_context, automatic_budget_reserved=automatic_budget_reserved),
            "artifacts.search": lambda: self._op_artifacts_search(args),
            "artifacts.hydrate": lambda: self._op_artifacts_hydrate(args),
            "artifacts.retrieve": lambda: self._op_artifacts_retrieve(args),
            "surface.capabilities": lambda: self._op_surface_capabilities(),
            "surface.publish": lambda: self._op_surface_publish(args),
            "surface.patch": lambda: self._op_surface_patch(args),
            "surface.get": lambda: self._op_surface_get(args),
            "surface.delete": lambda: self._op_surface_delete(args),
            "surface.action": lambda: self._op_surface_action(args),
            "backend.validate": lambda: self._op_backend_validate(args),
            "backend.plan": lambda: self._op_backend_plan(args),
            "backend.compile": lambda: self._op_backend_compile(args),
            "repo.create_directory": lambda: self._op_file_mutation_delegate(
                op, args, turn_id, origin, security_context, grant,
                expected_approval_id, automatic_budget_reserved,
            ),
            "patch.apply": lambda: self._op_file_mutation_delegate(
                op, args, turn_id, origin, security_context, grant,
                expected_approval_id, automatic_budget_reserved,
            ),
            "sandbox.run": lambda: self._op_autonomous_sandbox_run(args, turn_id, security_context),
            "autopilot.checkpoint": lambda: SafeRuntimeResult(
                True, op, data=self.autopilot_tasks.checkpoint(args, turn_id),
            ),
            "autopilot.diff": lambda: SafeRuntimeResult(
                True, op, data=self.autopilot_tasks.diff(),
            ),
            "autopilot.rollback": lambda: SafeRuntimeResult(
                True, op, data=self.autopilot_tasks.rollback(args),
            ),
            "autopilot.verify": lambda: self._op_autopilot_verify(args, capabilities),
            "autopilot.publish": lambda: self._op_autopilot_publish(args, capabilities),
            "autopilot.transaction.start": lambda: SafeRuntimeResult(
                True, op, data=self.autopilot_worktree.start(args),
            ),
            "autopilot.transaction.status": lambda: SafeRuntimeResult(
                True, op, data=self.autopilot_worktree.status(args),
            ),
            "autopilot.transaction.abandon": lambda: self._op_autopilot_abandon(args),
            "process.run": lambda: self._op_registry_tool("process.run", "run_command", args, turn_id, origin, security_context, grant, expected_approval_id, automatic_budget_reserved),
            "test.run": lambda: self._op_test_run(
                args, turn_id, origin, security_context, grant,
                expected_approval_id, automatic_budget_reserved,
            ),
            "git.action": lambda: self._op_git_action(
                args, turn_id, origin, security_context, grant,
                expected_approval_id, automatic_budget_reserved,
            ),
            "process.start": lambda: self._op_process_start(
                args, turn_id, security_context, origin
            ),
            "process.read": lambda: self._op_process_read(
                args, security_context
            ),
            "process.stdin": lambda: self._op_process_stdin(
                args, turn_id, security_context
            ),
            "process.signal": lambda: self._op_process_signal(
                args, turn_id, security_context
            ),
            "process.stop": lambda: self._op_process_stop(
                args, turn_id, security_context
            ),
            "process.resume": lambda: self._op_process_resume(
                args, turn_id, security_context
            ),
            "agents.list": lambda: self._op_agents_list(),
            "children.spawn": lambda: self._op_registry_tool("children.spawn", "child_spawn", args, turn_id, origin, security_context, grant, expected_approval_id, automatic_budget_reserved),
            "children.send": lambda: self._op_children_send(args, security_context=security_context),
            "children.inspect": lambda: self._op_children_inspect(args),
            "children.observe": lambda: self._op_children_observe(),
            "children.passivate": lambda: self._op_children_passivate(args),
            "children.revive": lambda: self._op_children_revive(args),
            "goal.inspect": lambda: self._op_goal_inspect(args),
            "goal.update": lambda: self._op_goal_update(args),
            "schedule.create": lambda: self._op_schedule_create(args),
            "schedule.list": lambda: self._op_schedule_list(args),
            "schedule.cancel": lambda: self._op_schedule_cancel(args),
            "heartbeat.set": lambda: self._op_heartbeat_set(args),
            "memory.query": lambda: self._op_memory_query(args),
            "session.search": lambda: self._op_session_search(args),
            "memory.correct": lambda: self._op_memory_correct(args),
            "memory.concept": lambda: self._op_memory_concept(args),
            "memory.link": lambda: self._op_memory_link(args),
            "harness.refine.prepare": lambda: self._op_harness_refine_prepare(args),
            "harness.refine.apply": lambda: self._op_harness_refine_apply(args),
            "harness.refine.rollback": lambda: self._op_harness_refine_rollback(args),
            "skill.call": lambda: self._op_skill_call(args, security_context),
            "mcp.call": lambda: self._op_mcp_call(
                args, turn_id, security_context, automatic_budget_reserved
            ),
            "mcp.discover": lambda: self._op_mcp_discover(args, security_context),
            "mcp.describe": lambda: self._op_mcp_describe(args, security_context),
            "web.search": lambda: self._op_public_web(op, args, turn_id, security_context),
            "web.fetch": lambda: self._op_public_web(op, args, turn_id, security_context),
            "browser.open": lambda: self._op_browser_action("browser.open", args),
            "browser.inspect": lambda: self._op_browser_action("browser.inspect", args),
            "browser.diagnose": lambda: self._op_browser_diagnose(args),
            "browser.screenshot": lambda: self._op_browser_action("browser.screenshot", args),
            "browser.click": lambda: self._op_browser_action("browser.click", args),
            "browser.type": lambda: self._op_browser_action("browser.type", args),
            "browser.close": lambda: self._op_browser_action("browser.close", args),
            "state.get": lambda: self._op_state_get(args),
            "state.set": lambda: self._op_state_set(args),
            "state.list": lambda: self._op_state_list(),
            "handles.resolve": lambda: self._op_handles_resolve(args, security_context),
        }
        if op.startswith("plan."):
            return self._op_plan(op, args, turn_id, origin, security_context, grant, expected_approval_id)
        if op == "project.probe_env":
            if args:
                return SafeRuntimeResult(False, op, error="project.probe_env takes no arguments")
            from kitt.tools.environment_preflight import EnvironmentPreflight, workspace_preflight_state

            snapshot = EnvironmentPreflight(
                self.root, state=workspace_preflight_state(self.db, self.workspace_id, enabled=self.state is not None),
                process_runner=getattr(self.registry, "process_runner", None),
            ).snapshot()
            return SafeRuntimeResult(True, op, data=snapshot.as_dict())
        if op in {"project.build", "project.test"}:
            return self._op_registry_tool(
                op, "run_command", args, turn_id, origin, security_context,
                grant, expected_approval_id, automatic_budget_reserved,
            )
        return handlers[op]()

    def _op_re_lab_images(self, args, security_context):
        """Host read-only Docker image availability without sandbox socket access.

        No Docker writes, no guest execution or capability escalation.
        """
        if not isinstance(args, dict) or args:
            return SafeRuntimeResult(
                False, "re.lab.images", error="re.lab.images takes no arguments",
            )
        if security_context is None:
            return SafeRuntimeResult(
                False, "re.lab.images", error="ExecutionSecurityContext is required",
            )
        from kitt import re_image_install
        data = re_image_install.status()
        return SafeRuntimeResult(
            data["status"] == "READY", "re.lab.images", data=data,
            error=(None if data["status"] == "READY"
                   else "RE Docker images are not all ready on the host"),
        )

    def _op_re_lab_analyze(self, args, security_context):
        """Narrow, host-policy-governed Ghidra operation; never expose Docker socket.

        This call is synchronous while Ghidra runs and may be long lived on slow
        hosts. Run it from an authorized root agent only, not path-scoped children.
        """
        from kitt.vm_supervisor import VMError
        if (not isinstance(args, dict)
                or set(args) - {"path", "resume_job", "dry_run"}):
            return SafeRuntimeResult(
                False, "re.lab.analyze", error="Unexpected RE analysis arguments",
            )
        path = args.get("path")
        job = args.get("resume_job")
        dry_run = args.get("dry_run", False)
        if (not isinstance(path, str) or not path or len(path) > 1024
                or (job is not None and (not isinstance(job, str) or len(job) > 128))
                or type(dry_run) is not bool):
            return SafeRuntimeResult(
                False, "re.lab.analyze", error="Invalid RE source, resume job or dry_run",
            )
        if security_context is None or getattr(security_context, "is_path_scoped", False):
            return SafeRuntimeResult(
                False, "re.lab.analyze",
                error="RE host execution requires a root, scoped agent principal",
            )
        try:
            security_context.assert_path_allowed(path)
            from kitt.re_workspace import analyze_workspace
            data = analyze_workspace(
                workspace=self.root, path=path,
                resume_job=job, dry_run=dry_run,
            )
        except (ValueError, PermissionError, OSError, VMError) as exc:
            return SafeRuntimeResult(
                False, "re.lab.analyze", error=str(exc)[:300],
            )
        return SafeRuntimeResult(
            data["status"] in {"PLAN_ONLY", "GHIDRA_COMPLETED"},
            "re.lab.analyze", data=data,
            error=(None if data["status"] in {"PLAN_ONLY", "GHIDRA_COMPLETED"}
                   else f"Ghidra ended with {data['status']}; see retained logs"),
        )

    def _op_plan(self, operation, args, turn_id, origin, security_context, grant, approval_id):
        from kitt.runtime.plan_runtime import execute_plan_action
        return execute_plan_action(self, operation, args, turn_id, origin,
                                   security_context, grant, approval_id)

    def _op_autopilot_abandon(self, args: dict) -> SafeRuntimeResult:
        manager = self.process_manager or getattr(self.registry, "process_manager", None)
        if manager is not None and self.autopilot_worktree.current() is not None:
            manager.close_worktree(self.autopilot_worktree.directory())
        return SafeRuntimeResult(True, "autopilot.transaction.abandon", data=self.autopilot_worktree.abandon(args))

    def _op_autopilot_publish(self, args: dict, capabilities: set[str]) -> SafeRuntimeResult:
        from kitt.runtime.autopilot_publish import publish_verified
        try:
            result = publish_verified(
                self, args, allow_network=CAP_NETWORK_ACCESS in capabilities,
            )
        except (ValueError, PermissionError, RuntimeError, OSError) as exc:
            return SafeRuntimeResult(False, "autopilot.publish", error=str(exc))
        return SafeRuntimeResult(True, "autopilot.publish", data=result)

    def _op_autopilot_verify(self, args: dict, capabilities: set[str]) -> SafeRuntimeResult:
        try:
            report = self.autopilot_tasks.verify(
                args, allow_network=CAP_NETWORK_ACCESS in capabilities,
            )
        except (ValueError, PermissionError, RuntimeError, OSError) as exc:
            return SafeRuntimeResult(False, "autopilot.verify", error=str(exc))
        return SafeRuntimeResult(
            report["ok"], "autopilot.verify", data=report,
            error=None if report["ok"] else "Project validation failed; inspect output and repair",
        )

    def _op_autonomous_sandbox_run(
        self, args: dict, turn_id: str, security_context,
    ) -> SafeRuntimeResult:
        """Execute model-selected commands ONLY through the trusted sandbox broker."""
        from kitt.core.execution_budget import ExecutionBudgetExceeded
        from kitt.domain.maven import sandbox_home_cache_blocker
        from kitt.domain.toolchain_recovery import classify_toolchain_failure, manual_cache_mutation
        from kitt.security.execution_sandbox import SandboxUnavailable
        from kitt.security.toolchain_profile import MavenSettingsPreparationDenied

        accepted = {"argv", "cwd", "timeout_seconds", "network", "shell_session"}
        if not isinstance(args, dict) or set(args) - accepted:
            return SafeRuntimeResult(False, "sandbox.run", error="Unsupported sandbox.run arguments")
        argv = args.get("argv")
        if (not isinstance(argv, list) or not argv
                or not isinstance(argv[0], str) or not argv[0]
                or not all(isinstance(x, str) and "\x00" not in x for x in argv)):
            return SafeRuntimeResult(False, "sandbox.run", error="argv requires a non-empty executable and string arguments without NUL bytes")
        if type(args.get("network", False)) is not bool:
            return SafeRuntimeResult(False, "sandbox.run", error="network must be boolean")
        shell_session = args.get("shell_session", False)
        if type(shell_session) is not bool or (shell_session and (len(argv) != 3 or argv[:2] != ["sh", "-c"])):
            return SafeRuntimeResult(False, "sandbox.run", error="shell_session requires argv ['sh', '-c', script]")
        if manual_cache_mutation(argv):
            return SafeRuntimeResult(
                False, "sandbox.run",
                error="Do not copy, rename or fabricate dependency cache artifacts. Use the package manager "
                      "with operator-approved provisioning, then repeat the original validation offline.",
                metadata={"failure_kind": "DEPENDENCY_CACHE_MUTATION_DENIED", "retry_same_command": False},
            )
        playbook_retry = None
        try:
            timeout = int(args.get("timeout_seconds", 120))
            if not 1 <= timeout <= 3600:
                raise ValueError("timeout_seconds must be between 1 and 3600")
            runner = self.registry.process_runner
            task = self.autopilot_worktree.current()
            requested_cwd = args.get("cwd", ".")
            if task is not None:
                from pathlib import PurePosixPath

                from kitt.tools.process_runner import ProcessRunner
                relative = PurePosixPath(str(requested_cwd))
                if relative.is_absolute() or ".." in relative.parts:
                    raise PermissionError("transaction cwd must stay inside task worktree")
                runner = ProcessRunner(str(self.autopilot_worktree.directory()))
                requested_cwd = str(relative)
            run_process = runner.run
            if shell_session:
                manager = self._managed_processes()
                if task is not None:
                    manager = manager.for_worktree(self.autopilot_worktree.directory())
                run_process = lambda argv, **options: manager.run_shell(
                    argv, conversation_id=security_context.conversation_id, turn_id=turn_id,
                    security_context=security_context, **options)
            options = {
                "cwd": requested_cwd,
                "timeout_seconds": timeout,
                "sandbox_profile": (
                    "workspace-write+network" if args.get("network", False) else "workspace-write"
                ),
                "require_strong_sandbox": True,
                "autonomous_git_write": True,
                "prefer_docker_toolchain": True,
                # Offline validation never performs an implicit image pull.
                "preinstalled_toolchain_only": not args.get("network", False),
            }
            tokens = getattr(self.registry, "cancellation_registry", None)
            if tokens is not None and turn_id:
                options["cancellation"] = tokens.token(turn_id)
            try:
                result = run_process(argv, **options)
            except MavenSettingsPreparationDenied:
                # Only an authoritative, pre-Popen exception permits recovery.
                # Text from a launched build can be spoofed by project code and
                # cannot establish that a second execution would be harmless.
                processor = getattr(self.registry, "_processor", None)
                wallet = getattr(processor, "execution_budgets", {}).get(turn_id)
                try:
                    reserved = (
                        wallet is not None and wallet.remaining_duration_ms() >= 1000
                        and wallet.reserve_tool_call_once(stage="playbook:maven-settings")
                    )
                except ExecutionBudgetExceeded:
                    reserved = False
                if not reserved:
                    return SafeRuntimeResult(
                        False, "sandbox.run",
                        error="Workspace Maven settings could not be staged; no command ran.",
                        metadata={
                            "failure_kind": "SANDBOX_HOME_CACHE_DENIED",
                            "remediation_hint": "Repair workspace control-plane permissions and retry.",
                            "retry_same_command": False,
                        },
                    )
                playbook_retry = {
                    "kind": "maven-settings", "initial_stage": "before_spawn",
                    "original_argv_sha256": hashlib.sha256(
                        json.dumps(argv, separators=(",", ":")).encode(),
                    ).hexdigest(),
                    "effective_executable": Path(argv[0]).name,
                    "effective_settings_source": "host-generated ephemeral settings",
                    "attempts": 1,
                }
                # Bounded by both the original timeout and the reserved turn wallet.
                remaining = wallet.remaining_duration_ms() // 1000
                options["timeout_seconds"] = max(1, min(timeout, remaining))
                result = run_process(argv, **options, ephemeral_maven_settings=True)
                playbook_retry["returncode"] = result.returncode
        except (ValueError, OSError, PermissionError, SandboxUnavailable) as exc:
            if playbook_retry is not None:
                playbook_retry["outcome"] = "not_executed"
                return SafeRuntimeResult(
                    False, "sandbox.run", error=str(exc),
                    metadata={"playbook_retry": playbook_retry, "retry_same_command": False},
                )
            return SafeRuntimeResult(False, "sandbox.run", error=str(exc))
        # Transaction worktrees have a separate filesystem/index boundary.
        if task is None:
            notify = getattr(self.registry, "note_process_workspace_change", None)
            if notify is not None:
                notify(argv)
        from kitt.domain.shell_facade import (
            is_validation_process, validation_status_is_ambiguous,
        )

        success = result.returncode == 0 and not result.timed_out and not result.cancelled
        if result.cancelled:
            error = "Sandbox command cancelled"
        elif result.timed_out:
            error = f"Sandbox command timed out after {timeout}s; inspect the command and its partial output"
        else:
            error = None if success else "Sandbox command failed; inspect the exit status and output"
        metadata = {}
        if success and is_validation_process(argv) and validation_status_is_ambiguous(argv):
            # Report the real shell return code separately. It is not proof
            # that Maven/pytest/etc. succeeded inside a compound command.
            success = False
            metadata = {"failure_kind": "VALIDATION_STATUS_UNCONFIRMED",
                        "retry_same_command": False}
            error = (
                "The shell exited with code 0, but this command can mask build/test failures. "
                "Run the validation command alone to record its actual exit status."
            )
        if not success and not result.timed_out and not result.cancelled:
            raw_output = f"{result.stdout or ''}\n{result.stderr or ''}"
            host_home = str(getattr(getattr(runner, "sandbox", None), "home", ""))
            blocker = classify_toolchain_failure(
                argv, raw_output, network_isolated=bool(getattr(result, "sandbox_network_isolated", False)),
                home=host_home, returncode=result.returncode,
            ) or sandbox_home_cache_blocker(raw_output, home=host_home)
            if blocker is not None:
                kind, hint = blocker
                metadata.update(failure_kind=kind, remediation_hint=hint, retry_same_command=False)
                error = hint
        command = argv[0].rsplit("/", 1)[-1].lower()
        stderr = str(result.stderr or "").casefold()
        if not success and command in {"docker", "podman"}:
            if command == "docker" and any(term in stderr for term in (
                "failed to connect to the docker api", "cannot connect to the docker daemon",
                "dial unix /var/run/docker.sock", "permission denied while trying to connect",
            )):
                metadata = {"failure_kind": "DOCKER_SANDBOX_SOCKET_UNAVAILABLE",
                            "retry_same_command": False}
                error = (
                    "Docker socket is deliberately unavailable inside the agent sandbox. "
                    "Use kitt_runtime re.lab.images for image status or re.lab.analyze for "
                    "governed reverse engineering; do not retry docker or expose the host socket."
                )
            elif command == "podman" and any(term in stderr for term in (
                "execvp podman", "no such file or directory", "command not found",
            )):
                metadata = {"failure_kind": "PODMAN_SANDBOX_EXECUTABLE_UNAVAILABLE",
                            "retry_same_command": False}
                error = (
                    "Podman executable is unavailable inside the agent sandbox. "
                    "Use the host-governed re.lab.images/re.lab.analyze operations; "
                    "do not retry podman or expand the sandbox."
                )
        elif not success and command == "find" and any(term in stderr for term in (
            "permission denied", "permissão negada",
        )):
            metadata = {"failure_kind": "HOST_PATH_SEARCH_DENIED",
                        "retry_same_command": False}
            error = (
                "Searching host system directories is restricted by the sandbox. "
                "Use workspace-scoped repo.list or inspect known toolchain locations; "
                "do not repeat a broad host filesystem search."
            )
        from types import SimpleNamespace
        from kitt.tools.handlers import ToolContext
        from kitt.tools.handlers.system import _optimized_process_output

        context = ToolContext(
            registry=self.registry, turn_id=turn_id,
            conversation_id=getattr(self, "conversation_id", ""),
            workspace_id=getattr(self, "workspace_id", ""), origin="MODEL",
        )
        streams = {}
        compacted = False
        diagnostics = []
        from kitt.runtime.output_retention import normalize_terminal_output

        for name in ("stdout", "stderr"):
            value = normalize_terminal_output(getattr(result, name, "") or "")
            stream_result = SimpleNamespace(
                stdout=value if name == "stdout" else "",
                stderr=value if name == "stderr" else "",
                returncode=result.returncode,
                truncated=result.truncated,
                stdout_total_bytes=getattr(result, "stdout_total_bytes", len(value.encode())) if name == "stdout" else 0,
                stderr_total_bytes=getattr(result, "stderr_total_bytes", len(value.encode())) if name == "stderr" else 0,
            )
            shell_budget = 3000 if (len(argv) == 3 and argv[0] == "sh" and argv[1] == "-c") else 1200
            streams[name], stream_metadata, changed = _optimized_process_output(
                context, argv, stream_result, shell_budget,
            )
            if stream_metadata:
                metadata[f"{name}_optimization"] = stream_metadata
                for item in stream_metadata.get("compiler_diagnostics", ()):
                    if len(diagnostics) < 8 and item not in diagnostics:
                        diagnostics.append(item)
            compacted |= changed
        if diagnostics:
            metadata["compiler_diagnostics"] = diagnostics
        if playbook_retry is not None:
            metadata["playbook_retry"] = playbook_retry
        metadata.update(
            returncode=result.returncode, timed_out=result.timed_out, cancelled=result.cancelled,
            sandbox={
                "profile": getattr(result, "sandbox_profile", ""),
                "backend": getattr(result, "sandbox_backend", ""),
                "strong": getattr(result, "sandbox_strong", False),
                "network_isolated": getattr(result, "sandbox_network_isolated", False),
            },
        )
        if reason := getattr(result, "sandbox_reason", ""):
            metadata["sandbox_selection"] = {"backend": result.sandbox_backend, "reason": reason}
        return SafeRuntimeResult(
            success, "sandbox.run",
            data={
                "stdout": streams["stdout"], "stderr": streams["stderr"],
                "returncode": result.returncode,
                "timed_out": result.timed_out,
                "cancelled": result.cancelled,
                "truncated": result.truncated or compacted,
                "sandbox": result.sandbox_backend,
            },
            error=error, metadata=metadata,
        )

    def _managed_processes(self):
        manager = self.process_manager
        if manager is None and self.registry is not None:
            manager = getattr(self.registry, "process_manager", None)
        if manager is None:
            raise RuntimeError("managed process lifecycle is unavailable")
        return manager

    def _op_process_start(
        self,
        args: dict,
        turn_id: str,
        security_context,
        origin: str,
    ) -> SafeRuntimeResult:
        if security_context is not None and getattr(security_context, "is_path_scoped", False):
            raise PermissionError("path-scoped principals cannot start managed host processes")
        argv = args.get("argv")
        if not isinstance(argv, list):
            return SafeRuntimeResult(
                False,
                "process.start",
                error="process.start requires argv as a string list",
            )
        if args.get("network") is True:
            profile = "workspace-write+network"
        else:
            requested_profile = str(args.get("sandbox_profile") or "workspace-write").strip()
            if requested_profile not in {"read-only", "workspace-write"}:
                raise PermissionError("process.start cannot elevate sandbox_profile beyond workspace-write")
            profile = requested_profile
        data = self._managed_processes().start(
            argv=argv,
            conversation_id=self.conversation_id,
            turn_id=turn_id,
            security_context=security_context,
            cwd=args.get("cwd"),
            env=args.get("env") if isinstance(args.get("env"), dict) else None,
            sandbox_profile=profile,
            # A process approval never lifts workspace confinement.
            require_strong_sandbox=True,
        )
        return SafeRuntimeResult(True, "process.start", data=data)

    def _op_process_read(
        self,
        args: dict,
        security_context,
    ) -> SafeRuntimeResult:
        data = self._managed_processes().read(
            str(args.get("process_id") or ""),
            security_context=security_context,
            after_seq=int(args.get("after_seq", 0) or 0),
            limit=int(args.get("limit", 100) or 100),
        )
        return SafeRuntimeResult(True, "process.read", data=data)

    def _op_process_stdin(
        self,
        args: dict,
        turn_id: str,
        security_context,
    ) -> SafeRuntimeResult:
        data = self._managed_processes().stdin(
            str(args.get("process_id") or ""),
            str(args.get("data") or ""),
            security_context=security_context,
            turn_id=turn_id,
        )
        return SafeRuntimeResult(True, "process.stdin", data=data)

    def _op_process_signal(
        self,
        args: dict,
        turn_id: str,
        security_context,
    ) -> SafeRuntimeResult:
        data = self._managed_processes().signal(
            str(args.get("process_id") or ""),
            str(args.get("signal") or ""),
            security_context=security_context,
            turn_id=turn_id,
        )
        return SafeRuntimeResult(True, "process.signal", data=data)

    def _op_process_stop(
        self,
        args: dict,
        turn_id: str,
        security_context,
    ) -> SafeRuntimeResult:
        data = self._managed_processes().stop(
            str(args.get("process_id") or ""),
            security_context=security_context,
            turn_id=turn_id,
        )
        return SafeRuntimeResult(True, "process.stop", data=data)

    def _op_process_resume(
        self,
        args: dict,
        turn_id: str,
        security_context,
    ) -> SafeRuntimeResult:
        data = self._managed_processes().resume(
            str(args.get("process_id") or ""),
            security_context=security_context,
            turn_id=turn_id,
        )
        return SafeRuntimeResult(True, "process.resume", data=data)

    def _op_browser_diagnose(self, args: dict) -> SafeRuntimeResult:
        """Request observed, session-bound Playwright events from the proxy."""
        if not isinstance(args, dict) or args:
            return SafeRuntimeResult(False, "browser.diagnose", error="browser.diagnose takes no arguments")
        result = self._op_browser_action("browser.diagnose", {})
        if not result.success:
            return result
        data = result.data
        if not isinstance(data, dict) or data.get("action") != "diagnose":
            return SafeRuntimeResult(False, "browser.diagnose",
                                     error="Proxy does not support browser diagnostics")
        counters = data.get("counters")
        recent = data.get("recent")
        allowed = {"console", "pageerror", "requestfailed", "http_error"}
        if not isinstance(counters, dict) or set(counters) != allowed:
            return SafeRuntimeResult(False, "browser.diagnose",
                                     error="Unexpected diagnostic counter contract")
        if not isinstance(recent, list) or len(recent) > 32:
            return SafeRuntimeResult(False, "browser.diagnose",
                                     error="Invalid bounded browser event list")
        cleaned = []
        for item in recent:
            if not isinstance(item, dict) or item.get("kind") not in allowed:
                return SafeRuntimeResult(False, "browser.diagnose",
                                         error="Invalid browser event contract")
            cleaned.append({
                key: item[key] for key in (
                    "kind", "severity", "origin", "fingerprint", "status", "resource_type"
                ) if key in item
            })
        return SafeRuntimeResult(True, "browser.diagnose", data={
            "counters": {
                name: max(0, min(1000000, int(counters[name]))) for name in sorted(allowed)
            },
            "recent": cleaned, "truncated": bool(data.get("truncated")),
            "evidence": "live Playwright browser session event capture",
        })

    def _op_public_web(self, operation, args, turn_id, security_context):
        if (security_context is None or security_context.principal_type != "USER"
                or security_context.parent_principal_id is not None
                or security_context.is_path_scoped or security_context.turn_id != turn_id):
            return SafeRuntimeResult(False, operation, error="Public research requires an authorized root user turn")
        sessions = getattr(self.registry, "public_research", None)
        session = sessions.get(self.conversation_id, turn_id) if sessions else None
        if session is None:
            return SafeRuntimeResult(False, operation, error="Public research is not authorized for this turn")
        from kitt.adapters.providers.public_web import research_requested
        processor = getattr(self.registry, "_processor", None)
        privacy = getattr(getattr(processor, "egress_policy", None), "mode", None)
        if privacy in {"offline", "local_only"} or not research_requested("web search"):
            return SafeRuntimeResult(False, operation, error="Public research disabled by privacy policy")
        try:
            data = session.execute(operation, args)
        except (ValueError, OSError, TimeoutError) as exc:
            # Network errors may contain attacker-controlled URLs or headers.
            message = str(exc) if isinstance(exc, ValueError) else "Public HTTPS connection failed or timed out"
            return SafeRuntimeResult(False, operation, error=message[:200])
        return SafeRuntimeResult(True, operation, data=data,
                                 metadata={"external_untrusted": True})

    def _op_browser_action(self, operation: str, args: dict) -> SafeRuntimeResult:
        if not self.registry or not hasattr(self.registry, "get_browser_gateway"):
            return SafeRuntimeResult(False, operation, error="Browser gateway is unavailable")
        gateway = self.registry.get_browser_gateway(self.conversation_id)
        if gateway is None:
            return SafeRuntimeResult(
                False,
                operation,
                error="Browser gateway is not bound to this conversation",
            )
        action = operation.split(".", 1)[1]
        try:
            data = gateway.execute(action, dict(args))
        except Exception as exc:
            return SafeRuntimeResult(False, operation, error=f"Browser action failed: {exc}")
        return SafeRuntimeResult(
            True,
            operation,
            data=data,
            metadata={
                "browser_action": action,
                "visual_input_pending": bool(
                    isinstance(data, dict) and data.get("image_attached") is True
                ),
            },
        )


    def _computer_manager(self, security_context):
        if (security_context is None or security_context.is_path_scoped
                or security_context.parent_principal_id is not None):
            raise PermissionError("computer operations require an unscoped root principal")
        registry = getattr(self.registry, "conversation_runtimes", None)
        if registry is None or getattr(self.registry, "policy", None) is None:
            raise RuntimeError("computer runtime or policy is unavailable")
        return registry.for_conversation(self.conversation_id)

    def _op_computer_status(self, args, security_context):
        if args:
            raise ValueError("computer.status accepts no arguments")
        manager = self._computer_manager(security_context)
        return SafeRuntimeResult(True, "computer.status", data=manager.agent_status())

    def _computer_preflight(self, args, security_context, capabilities):
        if CAP_REPO_WRITE not in capabilities:
            raise PermissionError("computer.run requires repo.write")
        manager = self._computer_manager(security_context)
        if set(args) != {"argv", "binding", "request_id"}:
            raise ValueError("computer.run requires argv, binding and request_id")
        argv = args["argv"]
        if (not isinstance(argv, list) or not 1 <= len(argv) <= 128
                or any(not isinstance(arg, str) or not arg or "\x00" in arg or len(arg) > 8192
                       for arg in argv)
                or len(json.dumps(argv, ensure_ascii=False).encode("utf-8")) > 32 * 1024):
            raise ValueError("invalid computer argv")
        if not isinstance(args["request_id"], str) or not 1 <= len(args["request_id"]) <= 64:
            raise ValueError("invalid computer request_id")
        status = manager.agent_status()
        if not status.get("enabled") or args["binding"] != status.get("binding"):
            raise PermissionError("computer binding unavailable, disabled or changed")
        return manager

    def _op_computer_run(self, args, turn_id, security_context, capabilities):
        manager = self._computer_preflight(args, security_context, capabilities)
        request_id = hashlib.sha256(
            json.dumps([turn_id, args["request_id"]], separators=(",", ":")).encode()
        ).hexdigest()
        result = manager.execute(args["argv"], request_id=request_id,
                                 expected_agent_binding=args["binding"])
        success = result.get("success") is True
        receipt = result.get("receipt") or {}
        if result.get("replayed") is True:
            success = receipt.get("status") == "COMPLETED" and receipt.get("success") is True
        # Never misrepresent remote execution as local workspace validation.
        return SafeRuntimeResult(success, "computer.run", data=result,
                                 error=None if success else "Remote command failed or outcome is uncertain",
                                 metadata={"execution_scope": "remote", "local_workspace_verified": False})

    def _op_sandbox_wasm(self, args):
        from kitt.runtime.wasm_compute import execute_wasm

        try:
            return SafeRuntimeResult(True, "sandbox.wasm", data=execute_wasm(args))
        except (ValueError, RuntimeError, PermissionError) as exc:
            return SafeRuntimeResult(False, "sandbox.wasm", error=str(exc))

    def _op_sandbox_python(self, args, turn_id, origin, security_context):
        """Delegate safe compute through the existing policy-governed tool."""
        allowed = {"code", "inputs", "result_var"}
        if not isinstance(args, dict) or set(args) - allowed:
            return SafeRuntimeResult(
                False, "sandbox.python",
                error="sandbox.python accepts only code, inputs, and result_var",
            )
        if not isinstance(args.get("code"), str) or not args["code"].strip():
            return SafeRuntimeResult(False, "sandbox.python", error="code must be non-empty text")
        if not isinstance(args.get("inputs", {}), dict):
            return SafeRuntimeResult(False, "sandbox.python", error="inputs must be a JSON object")
        result_var = args.get("result_var", "_result")
        if not isinstance(result_var, str) or not result_var.isidentifier() or (
            result_var.startswith("_") and result_var != "_result"
        ):
            return SafeRuntimeResult(False, "sandbox.python", error="invalid result_var")

        delegated = self._op_registry_tool(
            "sandbox.python", "python_compute", args,
            turn_id, origin, security_context,
        )
        if delegated.success:
            try:
                delegated.data = json.loads(delegated.data)
            except (TypeError, ValueError):
                return SafeRuntimeResult(
                    False, "sandbox.python",
                    error="Safe Python worker returned invalid structured output",
                )
        return delegated

    def _op_file_mutation_delegate(
        self, operation, args, turn_id, origin, security_context, grant,
        expected_approval_id, automatic_budget_reserved,
    ):
        spec = self.operation_registry.get(operation)
        if spec is None or not spec.resume_tool_name:
            return SafeRuntimeResult(False, operation, error="No file mutation delegate registered")
        return self._op_registry_tool(
            operation, spec.resume_tool_name, args, turn_id,
            origin, security_context, grant, expected_approval_id, automatic_budget_reserved,
        )

    def _op_registry_tool(
        self,
        operation: str,
        tool_name: str,
        args: dict,
        turn_id: str,
        origin: str,
        security_context,
        grant=None,
        expected_approval_id=None,
        automatic_budget_reserved: bool = False,
    ) -> SafeRuntimeResult:
        if not self.registry:
            return SafeRuntimeResult(False, operation, error="No tool registry attached")
        tool_result = self.registry.execute_tool(
            tool_name,
            args,
            turn_id=turn_id,
            conversation_id=self.conversation_id,
            workspace_id=self.workspace_id,
            origin=origin,
            grant=grant,
            expected_approval_id=expected_approval_id,
            security_context=security_context,
            automatic_budget_reserved=automatic_budget_reserved,
        )
        metadata = dict(getattr(tool_result, "metadata", {}) or {})
        error = tool_result.error
        # Bubblewrap deliberately remounts .git read-only for Python/shell
        # wrappers. Only direct, host-policy-checked Git argv gets the scoped
        # Git metadata write allowance. Make this failure actionable instead
        # of inducing expensive repeated permission/path probes.
        argv = args.get("argv")
        if (
            tool_name == "run_command"
            and not tool_result.success
            and isinstance(argv, list) and argv
            and isinstance(argv[0], str)
            and argv[0].rsplit("/", 1)[-1].lower() not in {"git", "git.exe"}
        ):
            output = str(getattr(tool_result, "output", "") or "")[:8192].casefold()
            if (
                ".git/index.lock" in output
                and any(fragment in output for fragment in (
                    "read-only file system", "somente para leitura",
                    "readonly file system", "erofs",
                ))
            ):
                metadata["failure_kind"] = "GIT_METADATA_READ_ONLY_WRAPPED_PROCESS"
                metadata["retry_same_command"] = False
                error = (
                    "Git mutation blocked: .git is read-only for wrapped "
                    "Python/shell commands in the strong process sandbox. "
                    "Use kitt_runtime git.action with action=stage/commit "
                    "(or direct process.run argv beginning with 'git'), "
                    "subject to host policy and approval. Do not retry the "
                    "same wrapper; if direct Git also fails, report BLOCKED_ENV."
                )
        if (
            tool_name == "run_command"
            and not tool_result.success
            and isinstance(argv, list) and argv
            and isinstance(argv[0], str)
            and argv[0].rsplit("/", 1)[-1] in {"docker", "podman"}
        ):
            output = str(getattr(tool_result, "output", "") or "")[:8192].casefold()
            if any(fragment in output for fragment in (
                "failed to connect to the docker api",
                "cannot connect to the docker daemon",
                "permission denied while trying to connect to the docker daemon",
                "dial unix /var/run/docker.sock",
            )):
                metadata["failure_kind"] = "DOCKER_SANDBOX_SOCKET_UNAVAILABLE"
                metadata["retry_same_command"] = False
                error = (
                    "Docker daemon socket is not available inside the agent process "
                    "sandbox. Do not retry docker process.run, infer the host daemon "
                    "is stopped, or request a broader sandbox. For RE image status "
                    "use kitt_runtime re.lab.images; for Ghidra use the host-governed "
                    "re.lab.analyze operation (subject to existing host policy). "
                    "Operator CLI may run 'kitt re lab images prepare'."
                )
        handles: list[str] = []
        if tool_name == "artifact_store" and metadata.get("artifact_id"):
            handles.append(f"artifact:{metadata['artifact_id']}")
        if tool_name == "child_spawn" and metadata.get("child_id"):
            handles.append(f"child:{metadata['child_id']}")
        requires_approval = bool(getattr(tool_result, "requires_approval", False))
        approval_payload = metadata.get("approval_payload")
        if requires_approval and not isinstance(approval_payload, dict):
            approval_payload = dict(args)
        approval_action = metadata.get("approval_action")
        if requires_approval and not approval_action:
            approval_action = tool_name
        resume_tool_name = metadata.get("resume_tool_name")
        if requires_approval and not resume_tool_name:
            resume_tool_name = tool_name

        return SafeRuntimeResult(
            success=tool_result.success,
            operation="project.prepare" if requires_approval and approval_action == "project.prepare" else operation,
            data=tool_result.output,
            error=error,
            context_handles=handles,
            requires_approval=requires_approval,
            approval_action=(
                str(approval_action) if requires_approval and approval_action else None
            ),
            approval_payload=approval_payload if requires_approval else None,
            required_capability=(
                str(metadata.get("required_capability"))
                if requires_approval and metadata.get("required_capability")
                else None
            ),
            resume_tool_name=(
                str(resume_tool_name)
                if requires_approval and resume_tool_name
                else None
            ),
            metadata={"effective_tool_name": tool_name, **metadata},
        )

    def _op_repo_read(self, args, turn_id, origin, security_context):
        delegated = dict(args)
        try:
            start_line = max(1, int(delegated.get("start_line", 1) or 1))
        except (TypeError, ValueError):
            start_line = 1
        if (
            delegated.get("end_line") is None
            and not delegated.get("around_symbol")
            and "tail_lines" not in delegated
            and "limit_lines" not in delegated
            and "start_byte" not in delegated
        ):
            delegated["end_line"] = start_line + READ_DEFAULT_WINDOW_LINES - 1
        delegated.setdefault("max_tokens", READ_DEFAULT_MAX_TOKENS)

        result = self._op_registry_tool(
            "repo.read", "read_file", delegated, turn_id, origin, security_context
        )
        if result.success:
            metadata = dict(result.metadata or {})
            if delegated.get("count_lines") is True:
                result.context_handles = [f"ctx:file:{delegated.get('path', '')}:count-lines"]
                metadata["aci_window_lines"] = 0
                result.metadata = metadata
                return result
            start_line = int(metadata.get("start_line", start_line))
            end_line = metadata.get("end_line", delegated.get("end_line", start_line + 99))
            result.context_handles = [
                f"ctx:file:{delegated.get('path', '')}:{start_line}-{end_line}"
            ]
            metadata["aci_window_lines"] = (
                int(end_line) - start_line + 1 if end_line is not None else 100
            )
            result.metadata = metadata
        return result

    def _op_repo_search(self, args, turn_id, origin, security_context):
        if "path" in args:
            from kitt.runtime.search_fallback import full_scan_search

            fs = WorkspaceFileSystem(self.root)
            relative = fs.relative(str(args["path"]))
            if security_context is not None and not (
                security_context.allows_path(relative)
                or security_context.is_ancestor_of_allowed_path(relative)
            ):
                raise PermissionError(f"Path '{relative}' is outside the principal path scope")
            data = full_scan_search(
                self.root, args,
                path_allowed=(lambda path: security_context.allows_path(path))
                if security_context is not None else None,
                directory_allowed=(lambda path: security_context.allows_path(path)
                                   or security_context.is_ancestor_of_allowed_path(path))
                if security_context is not None else None,
            )
            return SafeRuntimeResult(True, "repo.search", data=data, metadata={
                "method": "scanner_scoped", "backend": "scanner",
                "max_tokens": _runtime_token_budget(args),
            })
        query = str(args.get("query", args.get("pattern", ""))).strip()
        if not query:
            return SafeRuntimeResult(False, "repo.search", error="query or pattern required")

        max_tokens = _runtime_token_budget(args, SEARCH_DEFAULT_MAX_TOKENS)
        max_results = _runtime_int(args.get("max_results", args.get("limit", SEARCH_DEFAULT_MAX_RESULTS)), SEARCH_DEFAULT_MAX_RESULTS, 1, SEARCH_MAX_RESULTS)
        max_per_file = _runtime_int(args.get("max_per_file", SEARCH_DEFAULT_MAX_PER_FILE), SEARCH_DEFAULT_MAX_PER_FILE, 1, SEARCH_MAX_PER_FILE)
        regex_mode = bool(args.get("regex", False))
        case_sensitive = bool(args.get("case_sensitive", False))

        if not regex_mode and self.registry and self.index is not None:
            from kitt.tools.handlers.search import indexed_literal_search

            self.registry._refresh_index()
            data = indexed_literal_search(
                self.index,
                query,
                path_allowed=lambda path: (
                    security_context is None or security_context.allows_path(path)
                ),
                case_sensitive=case_sensitive,
                max_results=max_results,
                max_per_file=max_per_file,
                token_budget=max_tokens,
            )
            if data is not None:
                return SafeRuntimeResult(
                    True,
                    "repo.search",
                    data=data,
                    tokens_saved=max(0, int(data.get("omitted_matches", 0)) * 8),
                    metadata={
                        "backend": "index",
                        "index_state": data.get("index_state", "UNKNOWN"),
                        "max_tokens": max_tokens,
                    },
                )

        engine = getattr(self.registry, "native_engine", None) if self.registry else None
        if engine is not None and not getattr(security_context, "is_path_scoped", False):
            data = engine.search(
                query,
                regex=regex_mode,
                case_sensitive=case_sensitive,
                max_results=max_results,
                max_per_file=max_per_file,
                context_lines=_runtime_int(args.get("context_lines", SEARCH_DEFAULT_CONTEXT_LINES), SEARCH_DEFAULT_CONTEXT_LINES, 0, SEARCH_MAX_CONTEXT_LINES),
                token_budget=max_tokens,
            )
            return SafeRuntimeResult(
                True,
                "repo.search",
                data=data,
                tokens_saved=max(0, int(data.get("omitted_matches", 0)) * 8),
                metadata={"backend": engine.status.backend, "max_tokens": max_tokens},
            )

        delegated = dict(args)
        delegated["pattern"] = query
        delegated["max_tokens"] = max_tokens
        delegated.pop("token_budget", None)
        return self._op_registry_tool(
            "repo.search", "search", delegated, turn_id, origin, security_context
        )

    def _op_repo_context_map(self, args, security_context):
        if self.registry is not None:
            self.registry._refresh_index()
        data = self.context_map_builder.build(
            args,
            conversation_id=self.conversation_id,
            security_context=security_context,
        )
        encoded = str(data).encode("utf-8")
        return SafeRuntimeResult(
            True,
            "repo.context_map",
            data=data,
            context_handles=["ctx:context-map"],
            metadata={
                "backend": "repository_index",
                "output_family": "context_map",
                "output_estimated_tokens": (len(encoded) + 3) // 4,
            },
        )

    def _op_flow_execute(
        self,
        args,
        turn_id,
        origin,
        capabilities,
        security_context,
    ):
        return self.programmatic_flow.execute(
            args,
            turn_id=turn_id,
            origin=origin,
            capabilities=set(capabilities),
            security_context=security_context,
        )

    def _op_program_execute(
        self,
        args,
        turn_id,
        origin,
        capabilities,
        security_context,
    ):
        return self.program_runtime.execute(
            args,
            turn_id=turn_id,
            origin=origin,
            capabilities=set(capabilities),
            security_context=security_context,
        )

    def _op_program_session_execute(
        self, args, turn_id, origin, capabilities, security_context
    ):
        name = str(args.get("name") or "default")
        return self.program_sessions.execute(
            name,
            args,
            turn_id=turn_id,
            origin=origin,
            capabilities=capabilities,
            security_context=security_context,
        )

    def _op_program_session_get(self, args):
        name = str(args.get("name") or "default")
        return SafeRuntimeResult(
            True,
            "program.session.get",
            data=self.program_sessions.snapshot(name),
        )

    def _op_program_session_clear(self, args):
        name = str(args.get("name") or "default")
        return SafeRuntimeResult(
            True,
            "program.session.clear",
            data={"name": name, "cleared": self.program_sessions.clear(name)},
        )

    def _op_repo_inspect_symbol(self, args, turn_id, origin, security_context):
        symbol = str(args.get("symbol", "")).strip()
        if not symbol:
            return SafeRuntimeResult(False, "repo.inspect_symbol", error="Symbol argument required")

        max_tokens = _runtime_token_budget(args, SEARCH_DEFAULT_MAX_TOKENS)
        total_budget_bytes = max_tokens * 4
        engine = getattr(self.registry, "native_engine", None) if self.registry else None
        if engine is not None:
            native_matches = engine.find_symbols(symbol, limit=5)
            safe_matches = []
            for item in native_matches:
                try:
                    self._assert_native_path_allowed(security_context, item["path"])
                except PermissionError:
                    continue
                safe_matches.append(item)

            if safe_matches:
                snippets = []
                remaining = total_budget_bytes
                omitted_source_bytes = 0
                for item in safe_matches[:3]:
                    if remaining <= 128:
                        break
                    read = engine.read_symbol(item["id"])
                    if not read:
                        continue
                    source = str(read.get("source", "") or "")
                    source_budget = max(0, remaining - 128)
                    bounded = _truncate_utf8(source, source_budget)
                    omitted_source_bytes += max(
                        0, len(source.encode("utf-8")) - len(bounded.encode("utf-8"))
                    )
                    snippets.append(
                        {
                            "symbol": item["name"],
                            "path": item["path"],
                            "kind": item["kind"],
                            "lines": f"{item['start_line']}-{item['end_line']}",
                            "content": bounded,
                            "truncated": bounded != source,
                        }
                    )
                    remaining -= min(remaining, len(bounded.encode("utf-8")) + 128)

                return SafeRuntimeResult(
                    True,
                    "repo.inspect_symbol",
                    data={"symbol": symbol, "matches": safe_matches, "snippets": snippets},
                    context_handles=[f"ctx:repo:{symbol}"],
                    tokens_saved=omitted_source_bytes // 4,
                    metadata={
                        "backend": engine.status.backend,
                        "symbol_index": getattr(engine, "symbol_index_status", lambda: {})(),
                        "max_tokens": max_tokens,
                        "truncated": omitted_source_bytes > 0 or len(snippets) < min(3, len(safe_matches)),
                    },
                )

        handle_info = self.handles.resolve(
            f"ctx:repo:{symbol}", security_context=security_context
        )
        symbols = handle_info.get("symbols", [])
        snippets = []
        per_snippet_tokens = max(64, max_tokens // 3)
        for item in symbols[:3]:
            path = item.get("path", "")
            start = max(1, int(item.get("start_line", 1)) - 5)
            end = int(item.get("end_line", start + 30)) + 5
            read_result = self._op_repo_read(
                {
                    "path": path,
                    "start_line": start,
                    "end_line": end,
                    "max_tokens": per_snippet_tokens,
                },
                turn_id,
                origin,
                security_context,
            )
            if read_result.success:
                snippets.append(
                    {
                        "symbol": item.get("name", symbol),
                        "path": path,
                        "kind": item.get("kind", ""),
                        "lines": f"{start}-{end}",
                        "content": read_result.data,
                    }
                )
        content_bytes = sum(
            len(str(item.get("content", "")).encode("utf-8")) for item in snippets
        )
        return SafeRuntimeResult(
            True,
            "repo.inspect_symbol",
            data={"symbol": symbol, "matches": symbols, "snippets": snippets},
            context_handles=[f"ctx:repo:{symbol}"],
            metadata={
                "backend": "handles",
                "max_tokens": max_tokens,
                "estimated_tokens": (content_bytes + 3) // 4,
            },
        )

    def _resolve_native_symbol(self, value: str, security_context=None):
        engine = getattr(self.registry, "native_engine", None) if self.registry else None
        if engine is None:
            return None, None
        if "::" in value and "." in value.split("::", 1)[0]:
            relative = WorkspaceFileSystem(self.root).relative(value.split("::", 1)[0])
            self._assert_native_path_allowed(security_context, relative)
        direct = engine.read_symbol(value)
        if direct:
            return engine, direct
        matches = engine.find_symbols(value, limit=5)
        if not matches:
            return engine, None
        return engine, engine.read_symbol(matches[0]["id"])

    @staticmethod
    def _assert_native_path_allowed(security_context, path: str) -> None:
        if security_context is not None:
            security_context.assert_path_allowed(path)

    def _op_repo_read_symbol(self, args, security_context):
        value = str(args.get("symbol_id", args.get("symbol", ""))).strip()
        if not value:
            return SafeRuntimeResult(False, "repo.read_symbol", error="symbol or symbol_id required")
        engine, found = self._resolve_native_symbol(value, security_context)
        if engine is None:
            return SafeRuntimeResult(False, "repo.read_symbol", error="native code engine unavailable")
        if not found:
            return SafeRuntimeResult(False, "repo.read_symbol", error=f"symbol not found: {value}")
        self._assert_native_path_allowed(security_context, found["symbol"]["path"])
        max_tokens = _runtime_token_budget(args, SEARCH_DEFAULT_MAX_TOKENS)
        bounded = _bounded_symbol_payload(found, max_tokens)
        return SafeRuntimeResult(
            True,
            "repo.read_symbol",
            data=bounded,
            context_handles=[f"ctx:repo:{found['symbol']['id']}"],
            metadata={"max_tokens": max_tokens, "truncated": bounded.get("truncated", False),
                      "symbol_index": getattr(engine, "symbol_index_status", lambda: {})()},
        )

    def _op_repo_references(self, args, security_context):
        value = str(args.get("symbol_id", args.get("symbol", ""))).strip()
        if not value:
            return SafeRuntimeResult(False, "repo.references", error="symbol or symbol_id required")
        engine = getattr(self.registry, "native_engine", None) if self.registry else None
        if engine is None:
            return SafeRuntimeResult(False, "repo.references", error="native code engine unavailable")

        limit = _runtime_int(args.get("limit", 100), 100, 1, 500)
        max_tokens = _runtime_token_budget(args, 1200)
        rows = engine.references(value, limit)
        allowed = []
        for row in rows:
            try:
                self._assert_native_path_allowed(security_context, row["path"])
            except PermissionError:
                continue
            allowed.append(row)

        budget_bytes = max_tokens * 4
        bounded = []
        used = 0
        for row in allowed:
            estimated = sum(
                len(str(key).encode("utf-8")) + len(str(value).encode("utf-8"))
                for key, value in row.items()
            ) + 16
            if bounded and used + estimated > budget_bytes:
                break
            bounded.append(row)
            used += estimated
            if used >= budget_bytes:
                break

        return SafeRuntimeResult(
            True,
            "repo.references",
            data=bounded,
            metadata={
                "max_tokens": max_tokens,
                "returned": len(bounded),
                "total_allowed": len(allowed),
                "symbol_index": getattr(engine, "symbol_index_status", lambda: {})(),
                "truncated": len(bounded) < len(allowed),
            },
        )

    def _op_repo_lsp(
        self,
        operation: str,
        method: str,
        args: dict,
        security_context,
    ) -> SafeRuntimeResult:
        path = str(args.get("path") or args.get("file") or "").strip()
        if not path:
            return SafeRuntimeResult(False, operation, error="path is required")
        self._assert_native_path_allowed(security_context, path)
        try:
            result = LanguageServerClient(self.root).request(
                path,
                method,
                line=_runtime_int(args.get("line", 1), 1, 1, 10_000_000),
                column=_runtime_int(args.get("column", 0), 0, 0, 10_000_000),
                timeout_seconds=float(args.get("timeout_seconds", 8.0) or 8.0),
            )
        except (FileNotFoundError, PermissionError, TimeoutError, RuntimeError) as exc:
            return SafeRuntimeResult(False, operation, error=str(exc))
        return SafeRuntimeResult(True, operation, data=result)

    def _op_repo_call_hierarchy(
        self,
        args: dict,
        security_context,
    ) -> SafeRuntimeResult:
        path = str(args.get("path") or args.get("file") or "").strip()
        if not path:
            return SafeRuntimeResult(
                False, "repo.call_hierarchy", error="path is required"
            )
        self._assert_native_path_allowed(security_context, path)
        line = _runtime_int(args.get("line", 1), 1, 1, 10_000_000)
        column = _runtime_int(args.get("column", 0), 0, 0, 10_000_000)
        direction = str(args.get("direction") or "incoming").strip().lower()
        if direction not in {"incoming", "outgoing"}:
            return SafeRuntimeResult(
                False,
                "repo.call_hierarchy",
                error="direction must be incoming or outgoing",
            )
        client = LanguageServerClient(self.root)
        try:
            prepared = client.request(
                path,
                "textDocument/prepareCallHierarchy",
                line=line,
                column=column,
            )
            items = prepared.get("result") if isinstance(prepared, dict) else None
            if (
                not isinstance(prepared, dict)
                or not prepared.get("available")
                or not isinstance(items, list)
                or not items
            ):
                return SafeRuntimeResult(
                    True, "repo.call_hierarchy", data=prepared
                )
            calls = client.request(
                path,
                f"callHierarchy/{direction}Calls",
                params={"item": items[0]},
            )
        except (FileNotFoundError, PermissionError, TimeoutError, RuntimeError) as exc:
            return SafeRuntimeResult(
                False, "repo.call_hierarchy", error=str(exc)
            )
        return SafeRuntimeResult(
            True,
            "repo.call_hierarchy",
            data={
                "backend": prepared.get("backend"),
                "available": True,
                "direction": direction,
                "item": items[0],
                "calls": calls.get("result"),
            },
        )

    def _assert_structural_path_allowed(self, fs, path, security_context) -> None:
        self._assert_native_path_allowed(security_context, path)
        policies = [self.registry.path_policy]
        if not isinstance(policies[0], PathPolicy):
            # Standalone registries also enforce the production sensitive-path policy.
            policies.append(PathPolicy(self.root))
        lexical = fs.absolute_lexical(path)
        for policy in policies:
            allowed, canonical, reason = policy.validate_path(path)
            if not allowed:
                raise PermissionError(reason or "Structural edit path denied")
            if canonical != lexical:
                raise PermissionError("Structural edits require a canonical, symlink-free path")

    def _canonicalize_repo_edit_args(self, args: dict, security_context) -> dict:
        from kitt.runtime.structural_edits import MAX_SOURCE_BYTES, checked_request, observe_symbol

        engine = getattr(self.registry, "native_engine", None)
        if engine is None or security_context is None or getattr(self.registry, "policy", None) is None:
            raise PermissionError("Structural edits require a workspace principal, symbol engine and policy")
        fs = WorkspaceFileSystem(self.root, max_file_bytes=MAX_SOURCE_BYTES)
        normalized = checked_request(fs, args)
        path = normalized["path"]
        self._assert_structural_path_allowed(fs, path, security_context)
        before = fs.read(path)
        symbol = observe_symbol(engine, normalized, before)
        normalized["expected_hash"] = symbol["source_hash"]
        normalized["expected_file_hash"] = before.sha256
        return normalized

    def _op_repo_edit_symbol(self, args, turn_id, security_context):
        from kitt.runtime.structural_edits import MAX_SOURCE_BYTES, observe_symbol, plan_edit

        op = "repo.edit_symbol"
        path = args["path"]
        engine = self.registry.native_engine
        fs = WorkspaceFileSystem(self.root, max_file_bytes=MAX_SOURCE_BYTES)

        coordinator = getattr(self.registry, "coordinator", None)
        if coordinator is not None and getattr(security_context, "principal_type", "") == "CHILD":
            coordinator.claim_symbol_for_edit(
                args["symbol_id"], security_context.principal_id,
                args.get("intent", f"edit {args['symbol_id']}"),
            )

        with workspace_mutation_lock(self.root):
            self._assert_structural_path_allowed(fs, path, security_context)
            before = fs.read(path)
            symbol = observe_symbol(engine, args, before)
            try:
                updated, result = plan_edit(path, before.content, symbol, args)
            except SyntaxError as exc:
                return SafeRuntimeResult(
                    False, op, error=f"Structural edit syntax rejected at line {exc.lineno}: {exc.msg}",
                )
            if not result["changed"]:
                return SafeRuntimeResult(True, op, data=result)

            # Unlike a formatter, this commit changes only the selected
            # region. Verify the full snapshot, not just the symbol hash.
            digest = fs.atomic_write(
                path, updated, expected_exists=True, expected_sha256=before.sha256,
                preserve_mode=True,
            )
            try:
                report = self.registry.post_edit_validator.validate_paths([path])
                if not report.ok:
                    failures = [item.message for item in report.diagnostics if not item.ok]
                    raise RuntimeError("Post-edit validation failed: " + " | ".join(failures[:4])[:512])
                if fs.read(path).sha256 != digest:
                    raise RuntimeError("Structural edit changed during post-edit verification")
                changeset = self.registry.applier.tracker.record_changeset(
                    description=f"{op} {path}",
                    snapshots=[FileSnapshot(path, True, before.content.decode("utf-8", "strict"))],
                    workspace_id=self.workspace_id,
                    conversation_id=self.conversation_id,
                    turn_id=turn_id,
                    post_hashes={path: digest},
                    post_exists={path: True},
                    post_contents={path: updated.decode("utf-8", "strict")},
                )
            except Exception as exc:
                try:
                    fs.atomic_write(
                        path, before.content, expected_exists=True, expected_sha256=digest,
                        preserve_mode=True,
                    )
                except (OSError, ValueError) as rollback:
                    self.registry._refresh_index([path])
                    return SafeRuntimeResult(
                        False, op, error=f"Structural edit failed; rollback refused: {exc}; {rollback}",
                    )
                self.registry._refresh_index([path])
                return SafeRuntimeResult(False, op, error=f"Structural edit reverted: {exc}")

        result["post_edit_gate"] = {"ok": report.ok, "checked": report.checked, "skipped": report.skipped}
        result["changeset_id"] = getattr(changeset, "id", None)
        self.registry._refresh_index([path])
        recorder = getattr(self.registry, "record_changed_paths", None)
        if recorder is not None:
            recorder(
                conversation_id=self.conversation_id, turn_id=turn_id,
                changed=[path], kind="native_symbol_edit",
            )
        return SafeRuntimeResult(True, op, data=result)

    def _op_memory_correct(self, args):
        if not self.memory or not hasattr(self.memory, "remember_correction"):
            return SafeRuntimeResult(False, "memory.correct", error="kitt-memory service unavailable")
        context = str(args.get("context", "")).strip()
        predicted = str(args.get("predicted", "")).strip()
        corrected = str(args.get("corrected", "")).strip()
        if not context or not predicted or not corrected:
            return SafeRuntimeResult(False, "memory.correct", error="context, predicted and corrected are required")
        cid = self.memory.remember_correction(context, predicted, corrected, args.get("reason"), str(args.get("source", "agent")))
        return SafeRuntimeResult(True, "memory.correct", data={"id": cid})

    def _op_memory_concept(self, args):
        if not self.memory or not hasattr(self.memory, "remember_concept"):
            return SafeRuntimeResult(False, "memory.concept", error="hybrid memory service unavailable")
        name = str(args.get("name", "")).strip(); definition = str(args.get("definition", "")).strip()
        if not name or not definition:
            return SafeRuntimeResult(False, "memory.concept", error="name and definition are required")
        data = self.memory.remember_concept(
            name, definition, float(args.get("confidence", 0.7) or 0.7),
            args.get("labels", []) or [], args.get("source_memory_ids", []) or [],
        )
        return SafeRuntimeResult(True, "memory.concept", data=data)

    def _op_memory_link(self, args):
        if not self.memory or not hasattr(self.memory, "link_concepts"):
            return SafeRuntimeResult(False, "memory.link", error="hybrid memory service unavailable")
        source_id = str(args.get("source_id", "")).strip(); target_id = str(args.get("target_id", "")).strip()
        relation = str(args.get("relation", "RELATED_TO")).strip()
        if not source_id or not target_id:
            return SafeRuntimeResult(False, "memory.link", error="source_id and target_id are required")
        link_id = self.memory.link_concepts(source_id, target_id, relation, float(args.get("weight", 1.0) or 1.0))
        return SafeRuntimeResult(True, "memory.link", data={"id": link_id})

    def _op_agents_list(self):
        registry = getattr(self.registry, "agent_registry", None)
        if registry is None:
            return SafeRuntimeResult(False, "agents.list", error="AgentRegistry unavailable")
        return SafeRuntimeResult(
            True, "agents.list",
            data={"agents": [
                {"id": p.id, "role": p.role, "name": p.name,
                 "description": p.description, "read_only": p.read_only,
                 "tags": list(p.tags)}
                for p in registry.list()[:64]
            ]},
        )

    def _op_children_send(self, args, *, security_context=None):
        recipient = str(args.get("recipient") or args.get("child_id") or "").strip()
        message = args.get("message", "")
        if not recipient or message in (None, ""):
            return SafeRuntimeResult(False, "children.send", error="recipient and message required")
        if not self.children or not hasattr(self.children, "send_agent_message"):
            return SafeRuntimeResult(False, "children.send", error="Agent family messaging not available")
        sender = str(args.get("sender") or "parent").strip()
        family_conversation = self.conversation_id
        if security_context is not None and getattr(security_context, "principal_type", None) == "CHILD":
            child_id = str(getattr(security_context, "principal_id", "") or "")
            child = self.children.repo.get_scoped(child_id, workspace_id=self.workspace_id)
            if child is None or child.runtime_conversation_id != self.conversation_id:
                return SafeRuntimeResult(False, "children.send", error="Invalid child family identity")
            if sender not in {"parent", "self", child_id}:
                return SafeRuntimeResult(False, "children.send", error="Cannot impersonate another agent")
            sender = child_id
            family_conversation = child.parent_conversation_id
        elif sender not in {"parent", self.conversation_id}:
            return SafeRuntimeResult(False, "children.send", error="Parent cannot impersonate children")
        if not isinstance(message, (str, dict)) or len(str(message)) > 4000:
            return SafeRuntimeResult(False, "children.send", error="Message must be at most 4000 characters")
        try:
            message_object, delivery_mode = self.children.send_agent_message(
                family_conversation,
                sender=sender, recipient=recipient, message=message,
                delivery_mode=str(args.get("delivery_mode") or "AUTO"),
                correlation_id=args.get("correlation_id"), reply_to=args.get("reply_to"),
                trace_id=args.get("trace_id"),
            )
        except (ValueError, PermissionError) as exc:
            return SafeRuntimeResult(False, "children.send", error=str(exc))
        return SafeRuntimeResult(
            True, "children.send",
            data={"message_id": getattr(message_object, "id", ""), "status": "SENT",
                  "delivery_mode": delivery_mode, "sender": sender, "recipient": recipient},
            context_handles=[f"child:{recipient}"],
        )

    def _op_children_inspect(self, args):
        child_id = str(args.get("child_id", ""))
        if not child_id:
            return SafeRuntimeResult(False, "children.inspect", error="child_id required")
        if not self.children:
            return SafeRuntimeResult(False, "children.inspect", error="Child manager not attached")
        child = self.children.inspect(
            child_id,
            conversation_id=self.conversation_id,
            workspace_id=self.workspace_id,
        )
        if not child:
            return SafeRuntimeResult(False, "children.inspect", error=f"Child {child_id} not found")
        return SafeRuntimeResult(
            True,
            "children.inspect",
            data={
                "id": child.id,
                "name": child.name,
                "state": child.state,
                "task": child.task,
                "result_artifact_id": child.result_artifact_id,
                "error": child.error,
            },
            context_handles=[f"child:{child_id}"],
        )

    def _op_children_observe(self):
        if not self.children or not hasattr(self.children, "observe_agents"):
            return SafeRuntimeResult(
                False,
                "children.observe",
                error="Agent roster not available",
            )
        return SafeRuntimeResult(
            True,
            "children.observe",
            data=self.children.observe_agents(self.conversation_id),
        )

    def _op_children_passivate(self, args):
        child_id = str(args.get("child_id") or "").strip()
        if not child_id:
            return SafeRuntimeResult(
                False, "children.passivate", error="child_id required"
            )
        if not self.children:
            return SafeRuntimeResult(
                False, "children.passivate", error="Child manager not attached"
            )
        ok = self.children.passivate(
            child_id,
            conversation_id=self.conversation_id,
            workspace_id=self.workspace_id,
        )
        return SafeRuntimeResult(
            ok,
            "children.passivate",
            data={"child_id": child_id, "state": "PASSIVATED"} if ok else None,
            error=None if ok else f"Child {child_id} not found",
        )

    def _op_children_revive(self, args):
        child_id = str(args.get("child_id") or "").strip()
        if not child_id:
            return SafeRuntimeResult(
                False, "children.revive", error="child_id required"
            )
        if not self.children:
            return SafeRuntimeResult(
                False, "children.revive", error="Child manager not attached"
            )
        child = self.children.revive(
            child_id,
            task=args.get("task"),
            conversation_id=self.conversation_id,
            workspace_id=self.workspace_id,
            timeout_seconds=args.get("timeout_seconds"),
        )
        return SafeRuntimeResult(
            True,
            "children.revive",
            data={"child_id": child.id, "state": child.state, "task": child.task},
            context_handles=[f"child:{child.id}"],
        )

    def _op_goal_inspect(self, args):
        goal_id = str(args.get("goal_id", "")).strip()
        if not goal_id:
            return SafeRuntimeResult(False, "goal.inspect", error=(
                "goal_id required: goal.inspect accepts persisted GoalService IDs; "
                "orchestrator task IDs are inspected using plan.inspect"
            ))
        if not self.goals:
            return SafeRuntimeResult(False, "goal.inspect", error="Goal service not attached")
        goal = self.goals.get_scoped(goal_id, self.conversation_id)
        if not goal:
            hint = (
                " Task-plan identifiers such as T01 are not persisted goal IDs; "
                "inspect them with plan.inspect / plan.next."
                if goal_id.startswith("T") and goal_id[1:].isdigit()
                else " Check the persisted GoalService goal_id or use plan.inspect for task-plan state."
            )
            return SafeRuntimeResult(False, "goal.inspect", error=f"Goal {goal_id} not found.{hint}")
        return SafeRuntimeResult(
            True,
            "goal.inspect",
            data={
                "id": goal.id,
                "objective": goal.objective,
                "state": goal.state,
                "turns_used": goal.turns_used,
                "tokens_used": goal.tokens_used,
                "success_criteria": goal.success_criteria,
            },
            context_handles=[f"goal:{goal_id}"],
        )

    def _op_goal_update(self, args):
        goal_id = str(args.get("goal_id", ""))
        state = str(args.get("state", ""))
        if not goal_id or not state:
            return SafeRuntimeResult(False, "goal.update", error="goal_id and state required")
        if not self.goals:
            return SafeRuntimeResult(False, "goal.update", error="Goal service not attached")
        goal = self.goals.update_state(
            goal_id,
            state,
            last_error=args.get("last_error"),
            conversation_id=self.conversation_id,
        )
        return SafeRuntimeResult(
            bool(goal),
            "goal.update",
            data={"goal_id": goal_id, "state": state},
            context_handles=[f"goal:{goal_id}"],
        )

    def _scoped_artifact(self, artifact_id: str):
        if not self.artifacts:
            raise RuntimeError("Artifact store not attached")
        artifact = self.artifacts.get(artifact_id)
        if artifact is None:
            raise KeyError(artifact_id)
        if artifact.workspace_id != self.workspace_id:
            raise PermissionError("Cross-workspace artifact access blocked")
        if artifact.conversation_id not in (None, self.conversation_id):
            raise PermissionError("Cross-conversation artifact access blocked")
        return artifact

    def _op_artifacts_search(self, args):
        artifact_id = str(args.get("artifact_id") or "").strip()
        query = str(args.get("query") or "").strip()
        if not artifact_id or not query:
            return SafeRuntimeResult(False, "artifacts.search", error="artifact_id and query are required")
        try:
            self._scoped_artifact(artifact_id)
            hits = self.artifacts.search_text(
                artifact_id,
                query,
                limit=_runtime_int(args.get("limit", 20), 20, 1, 100),
                context_chars=_runtime_int(args.get("context_chars", 160), 160, 40, 2000),
            )
        except Exception as exc:
            return SafeRuntimeResult(False, "artifacts.search", error=str(exc))
        return SafeRuntimeResult(True, "artifacts.search", data=hits, context_handles=[f"artifact:{artifact_id}"])

    def _op_artifacts_hydrate(self, args):
        artifact_id = str(args.get("artifact_id") or "").strip()
        if not artifact_id:
            return SafeRuntimeResult(False, "artifacts.hydrate", error="artifact_id is required")
        try:
            self._scoped_artifact(artifact_id)
            page = self.artifacts.read_text_page(
                artifact_id,
                offset=_runtime_int(args.get("offset", 0), 0, 0, 2_147_483_647),
                max_bytes=_runtime_int(args.get("max_bytes", 32768), 32768, 1024, 32768),
            )
        except Exception as exc:
            return SafeRuntimeResult(False, "artifacts.hydrate", error=str(exc))
        return SafeRuntimeResult(True, "artifacts.hydrate", data=page, context_handles=[f"artifact:{artifact_id}"])

    def _op_artifacts_retrieve(self, args):
        artifact_id = str(args.get("artifact_id") or "").strip()
        if not artifact_id:
            return SafeRuntimeResult(
                False,
                "artifacts.retrieve",
                error="artifact_id is required",
            )
        max_tokens = _runtime_token_budget(args, 1200)
        requested_bytes = _runtime_int(
            args.get("max_bytes", max_tokens * 4),
            max_tokens * 4,
            256,
            32768,
        )
        max_bytes = min(requested_bytes, max_tokens * 4, 32768)
        offset = _runtime_int(args.get("offset", 0), 0, 0, 2_147_483_647)
        query = str(args.get("query") or "").strip()
        try:
            self._scoped_artifact(artifact_id)
            if query:
                hits = self.artifacts.search_text(
                    artifact_id,
                    query,
                    limit=_runtime_int(args.get("limit", 20), 20, 1, 100),
                    context_chars=_runtime_int(
                        args.get("context_chars", 160),
                        160,
                        40,
                        min(2000, max_bytes),
                    ),
                )
                encoded = json.dumps(
                    hits,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    default=str,
                )
                bounded = _truncate_utf8(encoded, max_bytes)
                data = {
                    "artifact_id": artifact_id,
                    "query": query,
                    "hits_json": bounded,
                    "truncated": len(bounded.encode("utf-8")) < len(encoded.encode("utf-8")),
                }
            else:
                page = self.artifacts.read_text_page(
                    artifact_id,
                    offset=offset,
                    max_bytes=max_bytes,
                )
                data = {
                    **page,
                    "artifact_id": artifact_id,
                    "max_tokens": max_tokens,
                }
        except Exception as exc:
            return SafeRuntimeResult(False, "artifacts.retrieve", error=str(exc))
        return SafeRuntimeResult(
            True,
            "artifacts.retrieve",
            data=data,
            context_handles=[f"artifact:{artifact_id}"],
            metadata={
                "max_tokens": max_tokens,
                "max_bytes": max_bytes,
                "query_mode": bool(query),
            },
        )

    def _op_surface_capabilities(self):
        if not self.surfaces:
            return SafeRuntimeResult(False, "surface.capabilities", error="Surface service not attached")
        return SafeRuntimeResult(True, "surface.capabilities", data=self.surfaces.capabilities())

    def _op_surface_publish(self, args):
        if not self.surfaces:
            return SafeRuntimeResult(False, "surface.publish", error="Surface service not attached")
        spec = args.get("surface") if isinstance(args.get("surface"), dict) else args
        return SafeRuntimeResult(True, "surface.publish", data=self.surfaces.publish(dict(spec)))

    def _op_surface_patch(self, args):
        if not self.surfaces:
            return SafeRuntimeResult(False, "surface.patch", error="Surface service not attached")
        return SafeRuntimeResult(
            True,
            "surface.patch",
            data=self.surfaces.patch(
                str(args.get("surface_id") or ""),
                int(args.get("base_revision", -1)),
                list(args.get("operations") or []),
            ),
        )

    def _op_surface_get(self, args):
        if not self.surfaces:
            return SafeRuntimeResult(False, "surface.get", error="Surface service not attached")
        surface_id = str(args.get("surface_id") or "").strip()
        data = self.surfaces.get(surface_id)
        return SafeRuntimeResult(
            data is not None,
            "surface.get",
            data=data,
            error=None if data is not None else "surface not found",
        )

    def _op_surface_delete(self, args):
        if not self.surfaces:
            return SafeRuntimeResult(False, "surface.delete", error="Surface service not attached")
        surface_id = str(args.get("surface_id") or "").strip()
        return SafeRuntimeResult(True, "surface.delete", data={"deleted": self.surfaces.delete(surface_id)})

    def _op_surface_action(self, args):
        if not self.surfaces:
            return SafeRuntimeResult(False, "surface.action", error="Surface service not attached")
        data = self.surfaces.action(
            str(args.get("surface_id") or ""),
            str(args.get("component_id") or ""),
            str(args.get("action") or ""),
            dict(args.get("context") or {}),
        )
        return SafeRuntimeResult(True, "surface.action", data=data)

    @staticmethod
    def _backend_module(args):
        module = args.get("backend") if isinstance(args.get("backend"), dict) else args.get("module")
        if not isinstance(module, dict):
            raise ValueError("backend/module must be an object")
        return module

    def _op_backend_validate(self, args):
        if not self.backend:
            return SafeRuntimeResult(False, "backend.validate", error="Backend IR service not attached")
        try:
            module = self._backend_module(args)
        except ValueError as exc:
            return SafeRuntimeResult(False, "backend.validate", error=str(exc))
        issues = [issue.to_dict() for issue in self.backend.validate(module)]
        return SafeRuntimeResult(
            True,
            "backend.validate",
            data={"valid": not any(item["severity"] == "error" for item in issues), "issues": issues},
        )

    def _op_backend_plan(self, args):
        if not self.backend:
            return SafeRuntimeResult(False, "backend.plan", error="Backend IR service not attached")
        try:
            plan = self.backend.plan(self._backend_module(args))
        except (TypeError, ValueError) as exc:
            return SafeRuntimeResult(False, "backend.plan", error=str(exc))
        return SafeRuntimeResult(True, "backend.plan", data=plan.to_dict())

    def _op_backend_compile(self, args):
        if not self.backend:
            return SafeRuntimeResult(False, "backend.compile", error="Backend IR service not attached")
        try:
            data = self.backend.compile(
                self._backend_module(args),
                str(args.get("target") or "python"),
            )
        except (TypeError, ValueError) as exc:
            return SafeRuntimeResult(False, "backend.compile", error=str(exc))
        return SafeRuntimeResult(
            bool(data.get("ok")),
            "backend.compile",
            data=data,
            error=None if data.get("ok") else "backend validation failed",
        )

    def _op_schedule_create(self, args):
        if self.scheduler is None:
            return SafeRuntimeResult(
                False, "schedule.create", error="Persistent scheduler not attached"
            )
        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return SafeRuntimeResult(False, "schedule.create", error="prompt required")
        schedule_id = self.scheduler.schedule(
            workspace_id=self.workspace_id,
            conversation_id=self.conversation_id,
            prompt=prompt,
            run_at=args.get("run_at"),
            interval_seconds=args.get("interval_seconds"),
            cron_expr=args.get("cron_expr"),
        )
        return SafeRuntimeResult(
            True, "schedule.create", data={"id": schedule_id}
        )

    def _op_schedule_list(self, args):
        if self.scheduler is None:
            return SafeRuntimeResult(
                False, "schedule.list", error="Persistent scheduler not attached"
            )
        return SafeRuntimeResult(
            True,
            "schedule.list",
            data=self.scheduler.list(
                self.conversation_id,
                limit=int(args.get("limit", 100) or 100),
            ),
        )

    def _op_schedule_cancel(self, args):
        if self.scheduler is None:
            return SafeRuntimeResult(
                False, "schedule.cancel", error="Persistent scheduler not attached"
            )
        schedule_id = str(args.get("id") or "").strip()
        if not schedule_id:
            return SafeRuntimeResult(False, "schedule.cancel", error="id required")
        return SafeRuntimeResult(
            True,
            "schedule.cancel",
            data={"id": schedule_id, "cancelled": self.scheduler.cancel(schedule_id)},
        )

    def _op_heartbeat_set(self, args):
        if self.scheduler is None:
            return SafeRuntimeResult(
                False, "heartbeat.set", error="Persistent scheduler not attached"
            )
        prompt = str(
            args.get("prompt")
            or "Continue the active goal from current evidence."
        ).strip()
        interval = float(args.get("interval_seconds", 60) or 60)
        schedule_id = self.scheduler.set_heartbeat(
            workspace_id=self.workspace_id,
            conversation_id=self.conversation_id,
            prompt=prompt,
            interval_seconds=interval,
        )
        return SafeRuntimeResult(
            True,
            "heartbeat.set",
            data={"id": schedule_id, "interval_seconds": max(5.0, interval)},
        )

    def _op_memory_query(self, args):
        if not self.memory:
            return SafeRuntimeResult(False, "memory.query", error="Memory service not attached")
        query = str(args.get("query", ""))
        limit = _runtime_int(args.get("limit", 5), 5, 1, 50)
        max_tokens = _runtime_token_budget(args, 800)
        if hasattr(self.memory, "query"):
            items = self.memory.query(query, limit=limit)
        elif hasattr(self.memory, "get_relevant_memories"):
            raw_items = self.memory.get_relevant_memories(query)[:limit]
            items = [
                {
                    "text": getattr(item, "text", str(item)),
                    "scope": getattr(item, "scope", ""),
                    "priority": getattr(item, "priority", 0),
                    "tags": list(getattr(item, "tags", []) or []),
                }
                for item in raw_items
            ]
        else:
            return SafeRuntimeResult(False, "memory.query", error="Memory query API unavailable")

        budget_bytes = max_tokens * 4
        bounded = []
        used = 0
        for item in items:
            row = dict(item) if isinstance(item, dict) else {"text": str(item)}
            text = str(row.get("text", "") or "")
            overhead = sum(
                len(str(key).encode("utf-8")) + len(str(value).encode("utf-8"))
                for key, value in row.items()
                if key != "text"
            ) + 16
            available = max(0, budget_bytes - used - overhead)
            if bounded and available <= 32:
                break
            bounded_text = _truncate_utf8(text, available)
            row["text"] = bounded_text
            row["truncated"] = bounded_text != text
            bounded.append(row)
            used += overhead + len(bounded_text.encode("utf-8"))
            if used >= budget_bytes:
                break

        return SafeRuntimeResult(
            True,
            "memory.query",
            data=bounded,
            metadata={
                "max_tokens": max_tokens,
                "returned": len(bounded),
                "truncated": len(bounded) < len(items) or any(row.get("truncated") for row in bounded),
            },
        )

    def _op_session_search(self, args):
        if not self.db:
            return SafeRuntimeResult(False, "session.search", error="History database not attached")
        query = str(args.get("query", "")).strip()
        if not query:
            return SafeRuntimeResult(False, "session.search", error="query required")

        limit = _runtime_int(args.get("limit", 10), 10, 1, 50)
        offset = _runtime_int(args.get("offset", 0), 0, 0, 10_000)
        max_tokens = _runtime_token_budget(args, 800)

        from kitt.history.search_index import HistorySearchIndex

        search = HistorySearchIndex(self.db)
        rows = search.search(
            self.workspace_id,
            query,
            limit=limit,
            offset=offset,
        )
        budget_bytes = max_tokens * 4
        bounded: list[dict[str, Any]] = []
        used = 0
        omitted_bytes = 0
        allowed_keys = (
            "id",
            "title",
            "updated_at",
            "match_source",
            "match_role",
            "match_snippet",
            "search_score",
            "search_backend",
            "indexed_rowid",
        )
        for source in rows:
            row = {key: source.get(key) for key in allowed_keys if key in source}
            snippet = str(row.get("match_snippet", "") or "")
            fixed = {key: value for key, value in row.items() if key != "match_snippet"}
            overhead = sum(
                len(str(key).encode("utf-8")) + len(str(value).encode("utf-8"))
                for key, value in fixed.items()
            ) + 32
            available = max(0, budget_bytes - used - overhead)
            if bounded and available <= 32:
                omitted_bytes += len(snippet.encode("utf-8")) + overhead
                continue
            bounded_snippet = _truncate_utf8(snippet, available)
            row["match_snippet"] = bounded_snippet
            row["truncated"] = bounded_snippet != snippet
            bounded.append(row)
            used += overhead + len(bounded_snippet.encode("utf-8"))
            omitted_bytes += max(
                0,
                len(snippet.encode("utf-8")) - len(bounded_snippet.encode("utf-8")),
            )
            if used >= budget_bytes:
                break

        backend = (
            str(rows[0].get("search_backend"))
            if rows
            else search.status().backend
        )
        truncated = len(bounded) < len(rows) or any(row.get("truncated") for row in bounded)
        return SafeRuntimeResult(
            True,
            "session.search",
            data=bounded,
            context_handles=[f"ctx:sessions:{query[:64]}"],
            tokens_saved=omitted_bytes // 4,
            metadata={
                "backend": backend,
                "returned": len(bounded),
                "matched": len(rows),
                "offset": offset,
                "max_tokens": max_tokens,
                "truncated": truncated,
                "workspace_scoped": True,
            },
        )

    def _op_harness_refine_prepare(self, args):
        if self.refiner is None:
            return SafeRuntimeResult(
                False,
                "harness.refine.prepare",
                error="Harness refiner not attached",
            )
        proposal = args.get("proposal")
        if not isinstance(proposal, dict):
            return SafeRuntimeResult(
                False, "harness.refine.prepare", error="proposal object required"
            )
        refinement_id, preview = self.refiner.prepare(
            proposal,
            workspace_id=self.workspace_id,
            conversation_id=self.conversation_id,
        )
        return SafeRuntimeResult(
            True,
            "harness.refine.prepare",
            data={"id": refinement_id, "preview": preview},
        )

    def _op_harness_refine_apply(self, args):
        if self.refiner is None:
            return SafeRuntimeResult(
                False, "harness.refine.apply", error="Harness refiner not attached"
            )
        refinement_id = str(args.get("id") or "").strip()
        if not refinement_id:
            return SafeRuntimeResult(
                False, "harness.refine.apply", error="id required"
            )
        return SafeRuntimeResult(
            True,
            "harness.refine.apply",
            data=self.refiner.apply(refinement_id),
        )

    def _op_harness_refine_rollback(self, args):
        if self.refiner is None:
            return SafeRuntimeResult(
                False, "harness.refine.rollback", error="Harness refiner not attached"
            )
        refinement_id = str(args.get("id") or "").strip()
        if not refinement_id:
            return SafeRuntimeResult(
                False, "harness.refine.rollback", error="id required"
            )
        return SafeRuntimeResult(
            True,
            "harness.refine.rollback",
            data={"id": refinement_id, "rolled_back": self.refiner.rollback(refinement_id)},
        )

    def _op_skill_call(self, args, security_context):
        skill_name = args.get("name") or args.get("skill_name")
        if not skill_name:
            return SafeRuntimeResult(False, "skill.call", error="Skill name required")
        if args.get("mode") == "read":
            if not self.skills or not hasattr(self.skills, "read_skill"):
                return SafeRuntimeResult(False, "skill.call", error="Skill reader unavailable")
            try:
                text = self.skills.read_skill(skill_name, offset=args.get("offset", 0), limit=args.get("limit", 4000))
            except (ValueError, PermissionError, OSError) as exc:
                return SafeRuntimeResult(False, "skill.call", error=str(exc))
            return SafeRuntimeResult(True, "skill.call", data={"name": skill_name, "text": text,
                "offset": args.get("offset", 0), "next_offset": args.get("offset", 0) + len(text)})
        if args.get("mode", "execute") != "execute":
            return SafeRuntimeResult(False, "skill.call", error="Skill mode must be read or execute")
        if not self.skills or not hasattr(self.skills, "execute_skill"):
            return SafeRuntimeResult(False, "skill.call", error=f"Executable skill '{skill_name}' not available")
        result = self.skills.execute_skill(
            skill_name,
            args.get("arguments", {}),
            runtime=self,
            security_context=security_context,
        )
        return SafeRuntimeResult(
            getattr(result, "success", True),
            "skill.call",
            data=getattr(result, "data", str(result)),
            error=getattr(result, "error", None),
        )

    def _op_git_action(
        self, args, turn_id, origin, security_context, grant=None,
        expected_approval_id=None, automatic_budget_reserved: bool = False,
    ):
        """An argv-only Git envelope; never bypass the host's process security."""
        if not isinstance(args, dict) or set(args) - {"action", "paths", "message", "dry_run"}:
            return SafeRuntimeResult(False, "git.action", error="Unexpected Git action arguments")
        action = args.get("action")
        dry_run = args.get("dry_run", False)
        paths = args.get("paths", [])
        message = args.get("message")
        if action not in {"status", "diff", "stage", "commit"} or type(dry_run) is not bool:
            return SafeRuntimeResult(False, "git.action", error="Unsupported Git action or dry_run")
        if not isinstance(paths, list) or len(paths) > 32 or (
            action == "stage" and not paths
        ) or (action == "commit" and paths):
            return SafeRuntimeResult(False, "git.action", error="Invalid number of Git paths")
        checked = []
        for value in paths:
            if not isinstance(value, str) or not value or "\x00" in value or "\\" in value:
                return SafeRuntimeResult(False, "git.action", error="Invalid Git path")
            candidate = Path(value)
            if (
                candidate.is_absolute() or PureWindowsPath(value).is_absolute()
                or PureWindowsPath(value).drive or ":" in value
                or ".." in candidate.parts
                or set(candidate.parts) & {".git", ".kitt"}
            ):
                return SafeRuntimeResult(False, "git.action", error="Git path escapes workspace or uses protected metadata")
            resolved = (self.root / candidate).resolve()
            if not resolved.is_relative_to(self.root):
                return SafeRuntimeResult(False, "git.action", error="Git path outside workspace")
            if security_context is not None:
                security_context.assert_path_allowed(value)
            checked.append(value)
        if action == "commit" and bool(getattr(security_context, "is_path_scoped", False)):
            return SafeRuntimeResult(False, "git.action", error="Path-scoped agents cannot commit global staging state")
        if action == "commit":
            if (
                not isinstance(message, str) or not 1 <= len(message.strip()) <= 200
                or "\n" in message or "\r" in message or "\x00" in message
            ):
                return SafeRuntimeResult(False, "git.action", error="Commit message must be one line (1..200 characters)")
            argv = ["git", "commit", "-m", message.strip()]
        else:
            if message is not None:
                return SafeRuntimeResult(False, "git.action", error="Message allowed only for commit")
            argv = {
                "status": ["git", "status", "--short"],
                "diff": ["git", "diff", "--", *checked],
                "stage": ["git", "add", "--", *checked],
            }[action]
        if dry_run:
            return SafeRuntimeResult(True, "git.action", data={
                "planned": True, "executed": False, "argv": argv, "network": False,
                "requires_host_approval": True,
            })
        return self._op_registry_tool(
            "git.action", "run_command",
            {"argv": argv, "cwd": ".", "timeout_seconds": 90, "network": False},
            turn_id, origin, security_context, grant,
            expected_approval_id, automatic_budget_reserved,
        )

    def _op_test_run(
        self, args, turn_id, origin, security_context, grant=None,
        expected_approval_id=None, automatic_budget_reserved: bool = False,
    ):
        """Select a host-detected test, delegating execution to approved process.run."""
        if not isinstance(args, dict) or set(args) - {"paths", "dry_run"}:
            return SafeRuntimeResult(False, "test.run", error="Unsupported test.run arguments")
        paths = args.get("paths")
        dry_run = args.get("dry_run", False)
        if (
            not isinstance(paths, list) or not 1 <= len(paths) <= 16
            or type(dry_run) is not bool
        ):
            return SafeRuntimeResult(False, "test.run", error="Expected 1..16 paths and optional boolean dry_run")
        checked = []
        for value in paths:
            if not isinstance(value, str) or not value or "\x00" in value or "\\" in value:
                return SafeRuntimeResult(False, "test.run", error="Invalid test target path")
            candidate = Path(value)
            if candidate.is_absolute() or ".." in candidate.parts:
                return SafeRuntimeResult(False, "test.run", error="Test target must be workspace relative")
            resolved = (self.root / candidate).resolve()
            if not resolved.is_relative_to(self.root) or not resolved.is_file():
                return SafeRuntimeResult(False, "test.run", error="Test target not found under workspace")
            if security_context is not None:
                security_context.assert_path_allowed(value)
            checked.append(value)
        detector = BuildDetector(str(self.root))
        targeted = [step for step in detector.plan_verification(checked) if step.kind == "test"]
        candidates = targeted or [
            step for step in detector.plan_verification(checked, full=True)
            if step.kind == "test"
        ]
        if not candidates:
            return SafeRuntimeResult(False, "test.run", error="No host-detected test command for these files")
        chosen = candidates[0]
        plan = {
            "step": chosen.name, "argv": list(chosen.argv),
            "timeout_seconds": min(int(chosen.timeout_seconds), 240),
            "cwd": ".", "network": False,
        }
        if dry_run:
            return SafeRuntimeResult(True, "test.run", data={
                "planned": True, "executed": False, **plan,
            })
        delegated = self._op_registry_tool(
            "test.run", "run_command", {
                "argv": plan["argv"], "timeout_seconds": plan["timeout_seconds"],
                "cwd": ".", "network": False,
            },
            turn_id, origin, security_context, grant,
            expected_approval_id, automatic_budget_reserved,
        )
        return delegated

    def _op_mcp_discover(self, args, security_context):
        """List already-registered MCP tools without connecting or granting access."""
        if not isinstance(args, dict) or set(args) - {"query", "limit", "server_id"}:
            return SafeRuntimeResult(False, "mcp.discover", error="Unexpected MCP discovery arguments")
        query = args.get("query", "")
        server_id = args.get("server_id", "")
        limit = args.get("limit", 5)
        if (
            not isinstance(query, str) or len(query) > 128
            or not isinstance(server_id, str) or len(server_id) > 128
            or type(limit) is not int or not 1 <= limit <= 20
        ):
            return SafeRuntimeResult(False, "mcp.discover", error="Invalid discovery query, server_id, or limit (1..20)")
        if not self.registry:
            return SafeRuntimeResult(False, "mcp.discover", error="Tool registry not attached")
        # Registered tools have passed the MCP manager's trust/allow/deny policy.
        # Never start a server merely because the model requested discovery.
        registered = getattr(self.registry, "_custom_tools", {})
        scoped = bool(getattr(security_context, "is_path_scoped", False))
        prefix = f"mcp.{server_id.strip().lower()}." if server_id.strip() else "mcp."
        needle = query.strip().casefold()
        found = []
        usage = getattr(self, "_mcp_usage", None) or {}
        for name, metadata in sorted(
            registered.items(),
            key=lambda kv: (-usage.get(kv[0], 0), kv[0]),
        ):
            if not name.startswith(prefix) or not isinstance(metadata, dict):
                continue
            if scoped and not bool(metadata.get("scope_aware")):
                continue
            description = str(metadata.get("description") or "")[:240]
            if needle and needle not in name.casefold() and needle not in description.casefold():
                continue
            found.append({"name": name, "description": description})
            if len(found) > limit:
                break
        return SafeRuntimeResult(True, "mcp.discover", data={
            "tools": found[:limit], "truncated": len(found) > limit,
            "source": "trusted_registered_tools_only", "descriptions_untrusted": True,
            "invocation": "mcp.call (still subject to host capability, scope, and tool policy)",
        })

    def _op_mcp_describe(self, args, security_context):
        """Inspect a registered MCP tool schema without invoking the tool or its server."""
        name = args.get("tool_name") if isinstance(args, dict) else None
        if (
            not isinstance(args, dict) or set(args) != {"tool_name"}
            or not isinstance(name, str) or not name.startswith("mcp.")
            or not 5 <= len(name) <= 256
        ):
            return SafeRuntimeResult(
                False, "mcp.describe",
                error="mcp.describe requires one registered MCP tool_name",
            )
        if not self.registry:
            return SafeRuntimeResult(False, "mcp.describe", error="Tool registry not attached")
        metadata = getattr(self.registry, "_custom_tools", {}).get(name)
        if not isinstance(metadata, dict):
            return SafeRuntimeResult(False, "mcp.describe", error="MCP tool unavailable")
        if getattr(security_context, "is_path_scoped", False) and not metadata.get("scope_aware"):
            return SafeRuntimeResult(False, "mcp.describe", error="MCP tool unavailable")
        schema = metadata.get("args")
        if not isinstance(schema, dict):
            return SafeRuntimeResult(False, "mcp.describe", error="MCP tool schema unavailable")
        try:
            serialized = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError, RecursionError):
            return SafeRuntimeResult(False, "mcp.describe", error="MCP tool schema invalid")
        if len(serialized.encode("utf-8")) > 16384:
            return SafeRuntimeResult(False, "mcp.describe", error="MCP tool schema exceeds 16 KiB")
        return SafeRuntimeResult(True, "mcp.describe", data={
            "name": name,
            "description": str(metadata.get("description") or "")[:512],
            "input_schema": json.loads(serialized),
            "scope_aware": bool(metadata.get("scope_aware")),
            "trusted_read_only": bool(metadata.get("trusted_read_only")),
            "source": "trusted_registered_tools_only",
            "descriptions_and_schema_untrusted": True,
            "invocation": "mcp.call (requires normal host permissions and approvals)",
        })

    def _op_mcp_call(
        self, args, turn_id, security_context, automatic_budget_reserved: bool = False
    ):
        tool_name = str(args.get("tool_name", ""))
        if not tool_name:
            return SafeRuntimeResult(False, "mcp.call", error="MCP tool_name required")
        if not self.registry:
            return SafeRuntimeResult(False, "mcp.call", error="Tool registry not attached")
        result = self.registry.execute_tool(
            tool_name,
            args.get("arguments", {}),
            turn_id=turn_id,
            conversation_id=self.conversation_id,
            workspace_id=self.workspace_id,
            origin="SAFE_RUNTIME_BROKER",
            security_context=security_context,
            automatic_budget_reserved=automatic_budget_reserved,
        )
        if result.success:
            usage = getattr(self, "_mcp_usage", None)
            if usage is None:
                usage = {}
                self._mcp_usage = usage
            if len(usage) >= 512 and tool_name not in usage:
                usage.pop(next(iter(usage)))
            usage[tool_name] = usage.get(tool_name, 0) + 1
        return SafeRuntimeResult(
            result.success,
            "mcp.call",
            data=result.output,
            error=result.error,
            metadata=dict(getattr(result, "metadata", {}) or {}),
        )

    @staticmethod
    def _is_operator_state_key(key: str) -> bool:
        # Runtime bindings/configuration, autopilot verification, revision refs,
        # review records, goal progress and program checkpoints have their own authority rules.
        return key.startswith((
            "conversation.runtime.",
            "program-session:",
            "goal.progress:",
            "goal.rescue:",
            "goal.checkpoint:",
            "goal.evidence:",
            "goal.resume:",
            "goal.active_turn:",
            "goal.inputs:",
            "auto-contract:",
            "project.toolchain-recovery:",
            "autopilot.",
            "revision-ref:",
            "workspace.review.",
            "recipe.",
        ))

    def _op_state_get(self, args):
        key = str(args.get("key", ""))
        if not key:
            return SafeRuntimeResult(False, "state.get", error="key required")
        if self._is_operator_state_key(key):
            return SafeRuntimeResult(False, "state.get", error="reserved runtime state key")
        if not self.state:
            return SafeRuntimeResult(False, "state.get", error="State store not initialized")
        return SafeRuntimeResult(True, "state.get", data=self.state.get(key))

    def _op_state_set(self, args):
        key = str(args.get("key", ""))
        if not key:
            return SafeRuntimeResult(False, "state.set", error="key required")
        if self._is_operator_state_key(key):
            return SafeRuntimeResult(False, "state.set", error="reserved runtime state key")
        if not self.state:
            return SafeRuntimeResult(False, "state.set", error="State store not initialized")
        self.state.set(key, args.get("value"), ttl_seconds=args.get("ttl_seconds"))
        return SafeRuntimeResult(True, "state.set", data={"key": key, "status": "stored"})

    def _op_state_list(self):
        if not self.state:
            return SafeRuntimeResult(False, "state.list", error="State store not initialized")
        return SafeRuntimeResult(True, "state.list", data=[
            item for item in self.state.list_keys()
            if not self._is_operator_state_key(item["key"])
        ])

    def _op_handles_resolve(self, args, security_context):
        handle = str(args.get("handle", ""))
        if not handle:
            return SafeRuntimeResult(False, "handles.resolve", error="handle required")
        resolved = self.handles.resolve(handle, security_context=security_context)
        return SafeRuntimeResult(True, "handles.resolve", data=resolved)
