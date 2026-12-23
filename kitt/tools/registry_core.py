from __future__ import annotations

from kitt.security.workspace_scope import (
    WorkspaceScopeRequired, check_requested_workspace_paths, require_workspace_path,
)
from kitt.tools.models import ToolResult

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from kitt.context_engine.engine import ContextEngine
from kitt.edit_format.applier import DiffApplier
from kitt.edit_format.parser import PatchParser
from kitt.formatting.engine import DynamicFormattingEngine
from kitt.index.repository import RepositoryIndex
from kitt.runtime.argument_contracts import (
    LIST_DEFAULT_LIMIT,
    LIST_MAX_ENTRIES,
    PROCESS_DEFAULT_TIMEOUT_SECONDS,
    SEARCH_DEFAULT_MAX_PER_FILE,
    SEARCH_DEFAULT_MAX_TOKENS,
    TOOL_LIST_DEFAULT_MAX_TOKENS,
    TOOL_PROCESS_DEFAULT_MAX_TOKENS,
    TOOL_READ_DEFAULT_MAX_TOKENS,
)
from kitt.tools.approval import ApprovalGrant, ApprovalManager
from kitt.tools.artifact_tools import ArtifactTools
from kitt.tools.child_tools import ChildTools
from kitt.tools.goal_tools import GoalTools
from kitt.tools.handlers import ToolContext, ToolHandler
from kitt.tools.handlers.files import (CreateDirectoryHandler, ListFilesHandler, ReadFileHandler, WriteFileHandler)
from kitt.tools.handlers.safe_runtime import SafeRuntimeHandler
from kitt.tools.handlers.search import RepositoryMapHandler, SearchHandler
from kitt.tools.handlers.services import (
    ArtifactListHandler,
    ArtifactReadHandler,
    ArtifactStoreHandler,
    ChildSpawnHandler,
    GoalAddGateHandler,
    GoalCreateHandler,
    HarnessRememberHandler,
    QueueInputHandler,
)
from kitt.tools.handlers.system import (
    ApplyPatchHandler,
    GitDiffHandler,
    GitStatusHandler,
    PythonComputeHandler,
    RunCommandHandler,
)
from kitt.tools.path_policy import WorkspacePathPolicy
from kitt.tools.policy_engine import PolicyEngine
from kitt.tools.process_runner import ProcessRunner
from kitt.tools.safe_python import SafePythonExecutor
from kitt.validation.post_edit import PostEditValidator


logger = logging.getLogger(__name__)


class ToolRegistry:
    """Executable tool registry and the canonical security boundary for tools."""

    def __init__(self, root_dir: str = ".", context_engine: ContextEngine | None = None):
        self.root_path = Path(root_dir).resolve()
        self.policy = PolicyEngine(root_dir=root_dir)
        self.path_policy = WorkspacePathPolicy(root_dir=root_dir)
        self.parser = PatchParser()
        self.approval_manager = ApprovalManager()
        self.safe_python = SafePythonExecutor()
        self.process_runner = ProcessRunner(root_dir)
        self.formatting_engine = DynamicFormattingEngine(
            self.root_path, self.process_runner
        )
        self.applier = DiffApplier(formatting_engine=self.formatting_engine)
        self.applier.tracker.root_dir = self.root_path
        self.post_edit_validator = PostEditValidator(
            self.root_path, self.process_runner
        )
        self._owns_context_engine = context_engine is None
        self.context_engine = context_engine if context_engine is not None else ContextEngine(
            repository_index=RepositoryIndex(self.root_path)
        )

        self.artifacts = None
        self.artifact_tools = None
        self.queue_service = None
        self.goal_service = None
        self.goal_tools = None
        self.child_manager = None
        self.child_tools = None
        self.harness_service = None
        self.memory_service = None
        self.skill_manager = None
        self.surface_service = None
        self.backend_service = None
        self.db = None
        self.workspace_id = ""
        self.event_bus = None
        self.metrics_collector = None
        self._processor = None
        from kitt.adapters.providers.public_web import ResearchSessions
        self.public_research = ResearchSessions()
        self._browser_gateway_lock = threading.RLock()
        self._browser_gateways: Dict[str, Any] = {}

        self._custom_tools: Dict[str, Dict[str, Any]] = {}
        self._safe_runtime_instance = None
        self.process_manager = None
        self.runtime_mode = "auto"
        self._handlers: Dict[str, ToolHandler] = {
            "kitt_runtime": SafeRuntimeHandler(),
            "list_files": ListFilesHandler(),
            "read_file": ReadFileHandler(),
            "create_directory": CreateDirectoryHandler(),
            "write_file": WriteFileHandler(),
            "search": SearchHandler(),
            "repository_map": RepositoryMapHandler(),
            "python_compute": PythonComputeHandler(),
            "apply_patch": ApplyPatchHandler(),
            "run_command": RunCommandHandler(),
            "git_status": GitStatusHandler(),
            "git_diff": GitDiffHandler(),
            "artifact_store": ArtifactStoreHandler(),
            "artifact_read": ArtifactReadHandler(),
            "artifact_list": ArtifactListHandler(),
            "queue_input": QueueInputHandler(),
            "goal_create": GoalCreateHandler(),
            "goal_add_gate": GoalAddGateHandler(),
            "child_spawn": ChildSpawnHandler(),
            "harness_remember": HarnessRememberHandler(),
        }

    def close(self) -> None:
        manager = getattr(self, "process_manager", None)
        if manager is not None:
            try:
                manager.close()
            except Exception:
                pass
            self.process_manager = None
        self.public_research.close()
        with self._browser_gateway_lock:
            self._browser_gateways.clear()
        if self._owns_context_engine and self.context_engine is not None:
            try:
                self.context_engine.close()
            except Exception:
                pass

    def bind_browser_gateway(self, conversation_id: str, gateway: Any) -> None:
        key = str(conversation_id or "").strip()
        if not key:
            raise ValueError("conversation_id is required for browser gateway binding")
        with self._browser_gateway_lock:
            self._browser_gateways[key] = gateway

    def get_browser_gateway(self, conversation_id: str):
        with self._browser_gateway_lock:
            return self._browser_gateways.get(str(conversation_id or "").strip())

    def clear_browser_gateway(self, conversation_id: str) -> None:
        with self._browser_gateway_lock:
            self._browser_gateways.pop(str(conversation_id or "").strip(), None)

    def drain_browser_images(self, conversation_id: str) -> list[Any]:
        gateway = self.get_browser_gateway(conversation_id)
        if gateway is None or not hasattr(gateway, "drain_images"):
            return []
        return list(gateway.drain_images())

    @staticmethod
    def _validate_dynamic_tool_contract(
        tool_name: str,
        handler: Any,
        description: str,
        schema: Optional[Dict[str, Any]],
    ) -> tuple[str, str, Dict[str, Any]]:
        name = str(tool_name or "").strip()
        if (
            not name
            or len(name) > 128
            or re.search(r"[\s\x00-\x1f\x7f]", name)
        ):
            raise ValueError(
                "Dynamic tool name must be 1..128 visible non-whitespace characters"
            )
        if not (
            callable(handler)
            or (
                hasattr(handler, "execute")
                and callable(getattr(handler, "execute"))
            )
        ):
            raise TypeError("Dynamic tool handler must be callable or expose execute()")

        normalized_description = str(description or "").strip()
        if len(normalized_description) > 4096:
            raise ValueError("Dynamic tool description exceeds 4096 characters")

        normalized_schema = {} if schema is None else schema
        if not isinstance(normalized_schema, dict):
            raise TypeError("Dynamic tool schema must be an object")
        try:
            encoded = json.dumps(
                normalized_schema,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("Dynamic tool schema must be JSON serializable") from exc
        if len(encoded.encode("utf-8")) > 65_536:
            raise ValueError("Dynamic tool schema exceeds 64 KiB")
        return name, normalized_description, dict(normalized_schema)

    def register(
        self,
        tool_name: str,
        handler: Any,
        description: str = "",
        schema: Optional[Dict[str, Any]] = None,
        owner_plugin_id: Optional[str] = None,
        *,
        scope_aware: bool = False,
        trusted_read_only: bool = False,
    ) -> None:
        """Register a dynamic plugin/MCP tool.

        Dynamic tools are not considered path-scope aware by default. This is
        intentionally fail-closed: a path-restricted child cannot escape its
        boundary through an opaque plugin or MCP implementation.
        """
        tool_name, description, schema = self._validate_dynamic_tool_contract(
            tool_name,
            handler,
            description,
            schema,
        )
        existing_custom = self._custom_tools.get(tool_name)
        if tool_name in self._handlers and existing_custom is None:
            raise ValueError(
                f"Dynamic tool '{tool_name}' cannot replace a built-in KITT tool"
            )
        if (
            existing_custom is not None
            and existing_custom.get("owner") != owner_plugin_id
        ):
            raise ValueError(
                f"Dynamic tool '{tool_name}' is already owned by another extension"
            )

        class _CustomHandler:
            def __init__(self, function):
                self.function = function

            def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
                if hasattr(self.function, "execute"):
                    result = self.function.execute(args)
                else:
                    result = self.function(args)
                if isinstance(result, ToolResult):
                    return result
                return ToolResult(success=True, output=str(result))

        wrapped_handler = (
            handler
            if (
                hasattr(handler, "execute")
                and callable(getattr(handler, "execute"))
                and not callable(handler)
            )
            else _CustomHandler(handler)
        )
        self._handlers[tool_name] = wrapped_handler
        self._custom_tools[tool_name] = {
            "name": tool_name,
            "description": description or f"Custom tool {tool_name}",
            "args": schema,
            "owner": owner_plugin_id,
            "scope_aware": bool(scope_aware),
            "trusted_read_only": bool(trusted_read_only),
        }
        if hasattr(self.policy, "allow_custom_tool"):
            self.policy.allow_custom_tool(
                tool_name,
                model_read_only=bool(trusted_read_only),
            )

    def unregister_by_owner(self, owner_plugin_id: str) -> int:
        to_remove = [
            name
            for name, metadata in self._custom_tools.items()
            if metadata.get("owner") == owner_plugin_id
        ]
        for name in to_remove:
            self._handlers.pop(name, None)
            self._custom_tools.pop(name, None)
            if hasattr(self.policy, "disallow_custom_tool"):
                self.policy.disallow_custom_tool(name)
        return len(to_remove)

    @property
    def repository_index(self):
        return getattr(self.context_engine, "index", None)

    def _refresh_index(self, paths: Optional[List[str]] = None) -> None:
        native = getattr(self, "native_engine", None)
        if native is not None and paths:
            for path in paths:
                native.invalidate_path(path)
        index = self.repository_index
        if index is None:
            return
        if paths and hasattr(index, "update_paths"):
            index.update_paths(paths)
        elif index.index_generation() == 0:
            index.build_or_update()

    def note_process_workspace_change(self, argv: list[str]) -> None:
        """Opaque executed processes can modify code even when they fail."""
        import shlex
        from kitt.domain.shell_facade import is_readonly_shell_script

        script = argv[2] if len(argv) == 3 and argv[:2] == ["sh", "-c"] else shlex.join(argv)
        engine = self.context_engine
        marker = getattr(engine, "mark_workspace_dirty", None)
        if marker is not None and not is_readonly_shell_script(script):
            marker()

    def attach_services(
        self,
        artifacts=None,
        queue_service=None,
        goal_service=None,
        child_manager=None,
        harness_service=None,
        memory_service=None,
        skill_manager=None,
        surface_service=None,
        backend_service=None,
        db=None,
    ) -> None:
        self.artifacts = artifacts
        self.artifact_tools = ArtifactTools(artifacts) if artifacts else None
        self.queue_service = queue_service
        self.goal_service = goal_service
        self.goal_tools = GoalTools(goal_service) if goal_service else None
        self.child_manager = child_manager
        self.child_tools = ChildTools(child_manager) if child_manager else None
        self.harness_service = harness_service
        self.memory_service = memory_service
        self.skill_manager = skill_manager
        self.surface_service = surface_service
        self.backend_service = backend_service
        self.db = db
        self.applier.tracker.attach_db(db)

    def attach_processor(self, processor) -> None:
        """Attach application-level edit observers after TurnProcessor is built."""
        self._processor = processor

    def record_edit_result(
        self,
        *,
        conversation_id: str,
        turn_id: str,
        edit_result,
        kind: str,
    ) -> None:
        """Record edits performed behind composite tool surfaces exactly once."""
        if not edit_result or not getattr(edit_result, "success", False):
            return
        changed = list(edit_result.applied_files + edit_result.created_files)
        processor = self._processor
        if processor is not None:
            processor.session_state.last_changeset = edit_result.changeset
            processor.working_set.touch_paths(
                conversation_id,
                changed,
                turn_id,
                weight=2.0,
                kind=kind,
            )
            processor._emit(
                "EditApplied",
                {"applied": edit_result.applied_files, "created": edit_result.created_files},
            )
        elif self.event_bus is not None:
            self.event_bus.publish(
                "EditApplied",
                {"applied": edit_result.applied_files, "created": edit_result.created_files},
            )

    def record_changed_paths(
        self, *, conversation_id: str, turn_id: str, changed: List[str], kind: str
    ) -> None:
        changed = [str(path) for path in changed if str(path)]
        if not changed:
            return
        processor = self._processor
        if processor is not None:
            processor.working_set.touch_paths(
                conversation_id, changed, turn_id, weight=2.0, kind=kind
            )
            processor._emit("EditApplied", {"applied": changed, "created": [], "kind": kind})
        elif self.event_bus is not None:
            self.event_bus.publish(
                "EditApplied", {"applied": changed, "created": [], "kind": kind}
            )

    def get_tool_definitions(
        self, enabled_tools: Optional[List[str]] = None
    ) -> List[Dict[str, Any]]:
        all_tools = [
            {
                "name": "kitt_runtime",
                "description": (
                    "Execute compact KITT operations (repo.*, artifacts.*, patch.*, process.*, sandbox.*, autopilot.*, children.*, goal.*, memory.*, state.*, handles.*). "
                    "In autonomous mode, prefer sandbox.run for unrestricted shell/build/file commands inside a verified workspace sandbox; "
                    "process.run retains host policy restrictions. For unattended development use autopilot.transaction.start or autopilot.checkpoint before edits, "
                    "autopilot.verify before reporting completion, and autopilot.publish only when prior operator authorization "
                    "has configured a GitHub repository and token. Use repo.create_directory for simple file operations."
                ),
            },
            {"name": "list_files", "description": "List files in directory"},
            {"name": "search", "description": "Search literal text or regex using bounded indexed/native retrieval"},
            {"name": "read_file", "description": "Read file lines with start_line and end_line bounds"},
            {"name": "repository_map", "description": "Get compact indexed repository map"},
            {
                "name": "python_compute",
                "description": (
                    "Run a side-effect-free subset of Python for calculations and JSON data transformation. "
                    "Accepts code, optional JSON inputs, and result_var. No imports, files, network, shell, "
                    "reflection, functions, classes, threads, or external packages."
                ),
            },
            {"name": "create_directory", "description": "Create a directory inside the workspace without invoking a shell"},
            {"name": "write_file", "description": "Create or overwrite content to a file"},
            {"name": "apply_patch", "description": "Apply SEARCH/REPLACE, unified diff, or bounded Begin Patch updates via one atomic edit engine"},
            {"name": "run_command", "description": "Run an executable directly without a shell; prefer dedicated filesystem tools for mutations"},
            {"name": "git_status", "description": "Show uncommitted git status"},
            {"name": "git_diff", "description": "Show git diff"},
            {"name": "artifact_store", "description": "Persist bounded large output outside model context"},
            {"name": "artifact_read", "description": "Read a persisted artifact by id"},
            {"name": "artifact_list", "description": "List artifacts for this conversation"},
            {"name": "queue_input", "description": "Queue steering or follow-up input"},
            {"name": "goal_create", "description": "Create a bounded autonomous goal"},
            {"name": "goal_add_gate", "description": "Add a quality gate to an active goal"},
            {"name": "child_spawn", "description": "Spawn an isolated child task with restricted scope and budget"},
            {"name": "harness_remember", "description": "Persist a learned guideline entry"},
        ]
        schemas = {
            "kitt_runtime": {
                "operation": "string",
                "arguments": "JSON object with operation-specific parameters",
            },
            "list_files": {
                "path": "relative dir, default .",
                "limit": f"int <= {LIST_MAX_ENTRIES}, default {LIST_DEFAULT_LIMIT}",
                "max_tokens": f"output token budget, default {TOOL_LIST_DEFAULT_MAX_TOKENS}",
            },
            "search": {
                "pattern": "literal text or regex",
                "regex": "bool, default false",
                "case_sensitive": "bool, default false",
                "limit": "int <=500, default 80",
                "max_per_file": f"int <=100, default {SEARCH_DEFAULT_MAX_PER_FILE}",
                "max_tokens": f"output token budget, default {SEARCH_DEFAULT_MAX_TOKENS}",
            },
            "read_file": {
                "path": "relative file, optional with around_symbol",
                "around_symbol": "indexed symbol name",
                "context_lines": "int, default 20",
                "start_line": "int >=1",
                "start_byte": "UTF-8 byte cursor from next_start_byte; takes precedence over start_line",
                "expected_file_hash": "full_file_hash from prior page; rejects changed files",
                "end_line": "int, max 5000 lines",
                "max_bytes": "int, optional output cap",
                "max_tokens": f"output token budget, default {TOOL_READ_DEFAULT_MAX_TOKENS}",
            },
            "repository_map": {
                "mode": "workspace|module|symbol|impact, default workspace",
                "query": "symbol/module/text",
                "path": "optional relative file/module path",
                "limit": "int <=500",
                "max_tokens": "int <=4000",
            },
            "python_compute": {
                "code": "safe Python subset",
                "inputs": "JSON object",
                "result_var": "name, default _result",
            },
            "create_directory": {"path": "relative directory"},
            "write_file": {
                "path": "relative file",
                "content": "full file text",
                "expected_content_hash": "optional sha256",
            },
            "apply_patch": {"patch": "SEARCH/REPLACE, standard unified diff, or *** Begin Patch Update File hunks"},
            "run_command": {
                "argv": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "cwd": "optional workspace-relative directory",
                "timeout_seconds": f"optional int, default {PROCESS_DEFAULT_TIMEOUT_SECONDS}",
                "network": "optional bool, default false; true requires network authority",
                "max_tokens": f"output token budget, default {TOOL_PROCESS_DEFAULT_MAX_TOKENS}",
            },
            "git_status": {"max_tokens": "output token budget, default 600"},
            "git_diff": {"max_tokens": "output token budget, default 1200"},
            "artifact_read": {"artifact_id": "id", "offset": "int", "limit": "int"},
            "goal_create": {"objective": "text", "token_budget": "optional int"},
            "goal_add_gate": {"command": "validation command"},
            "child_spawn": {"task": "text", "scope": "optional path/tool constraints"},
            "harness_remember": {"text": "guideline text"},
        }
        for tool in all_tools:
            schema = schemas.get(tool["name"])
            if schema is not None:
                tool["args"] = schema
        for custom_tool in self._custom_tools.values():
            all_tools.append(
                {
                    "name": custom_tool["name"],
                    "description": custom_tool["description"],
                    "args": custom_tool["args"],
                }
            )
        if enabled_tools is None:
            return all_tools
        enabled = set(enabled_tools)
        return [tool for tool in all_tools if tool["name"] in enabled]

    def _record_approved_principal_continuation(
        self,
        security_context,
        turn_id: str,
        result: ToolResult,
    ) -> None:
        """Record post-approval continuation without widening privileges."""
        principal_type = str(getattr(security_context, "principal_type", "") or "").upper()
        principal_id = str(getattr(security_context, "principal_id", "") or "").strip()
        if principal_type == "CHILD":
            if self.child_manager and hasattr(
                self.child_manager, "on_approved_action_executed"
            ):
                self.child_manager.on_approved_action_executed(
                    principal_id, turn_id, result.output
                )
            return

        if principal_type == "GOAL" and self.db is not None:
            from kitt.runtime.state import RuntimeStateStore

            store = RuntimeStateStore(
                self.db,
                security_context.workspace_id,
                security_context.conversation_id,
            )
            metadata = getattr(result, "metadata", {}) or {}
            affected_paths = []

            def add_affected_path(value) -> None:
                if not value or len(affected_paths) >= 32:
                    return
                is_safe, target, _error = self.path_policy.validate_path(str(value))
                if not is_safe or target is None:
                    return
                try:
                    relative = target.relative_to(self.root_path).as_posix()
                except ValueError:
                    return
                if relative not in affected_paths:
                    affected_paths.append(relative)

            if isinstance(metadata, dict):
                add_affected_path(metadata.get("path"))
                edit_result = metadata.get("edit_result")
                if edit_result is not None:
                    for path in list(getattr(edit_result, "applied_files", None) or []):
                        add_affected_path(path)
                    for path in list(getattr(edit_result, "created_files", None) or []):
                        add_affected_path(path)
                for key in ("changed_paths", "affected_paths"):
                    values = metadata.get(key)
                    if isinstance(values, (list, tuple, set)):
                        for path in values:
                            add_affected_path(path)
                            if len(affected_paths) >= 32:
                                break

            store.set(
                f"goal.resume:{principal_id}",
                {
                    "turn_id": turn_id,
                    "tool_output": str(result.output or "")[:32768],
                    "affected_paths": affected_paths,
                    "recorded_at": time.time(),
                },
                ttl_seconds=3600.0,
            )
            # Contract approvals are resumed by resolve_goal_approval only
            # after the pending action is consumed and its evidence persisted.
            # Resuming here races the scheduler and makes that second resume
            # report a failure even though the command already executed.
            if self.goal_service is not None and not self.goal_service.contract_items(principal_id):
                self.goal_service.resume_after_approval(
                    principal_id,
                    conversation_id=security_context.conversation_id,
                )
            if self.event_bus is not None:
                self.event_bus.publish(
                    "GoalApprovalContinuationRecorded",
                    {"goal_id": principal_id, "turn_id": turn_id},
                )

    def _validate_goal_fence(
        self,
        security_context,
        *,
        allow_waiting_approval: bool = False,
    ) -> None:
        if security_context is None:
            return
        token = getattr(security_context, "fencing_token", None)
        if not token:
            return
        if self.db is None:
            raise PermissionError("Goal execution requires database-backed lease fencing")
        owner = getattr(security_context, "fencing_owner_id", None)
        raw_subject_type = getattr(security_context, "fencing_subject_type", None)
        subject_type = (
            str(raw_subject_type).upper() if raw_subject_type is not None else None
        )
        subject_id = getattr(security_context, "fencing_subject_id", None)
        subject_conversation_id = getattr(
            security_context, "fencing_subject_conversation_id", None
        )
        if subject_type not in {None, "GOAL"}:
            raise PermissionError("Goal fence subject type is invalid")
        if not subject_id and getattr(security_context, "principal_type", None) == "GOAL":
            subject_id = getattr(security_context, "principal_id", None)
        if (
            not subject_conversation_id
            and subject_id
            and (
                subject_type == "GOAL"
                or getattr(security_context, "principal_type", None) == "GOAL"
            )
        ):
            subject_conversation_id = getattr(security_context, "conversation_id", None)
        if not owner or not subject_id:
            raise PermissionError("Goal execution is missing scheduler lease fencing token")
        with self.db.get_connection() as connection:
            row = connection.execute(
                """SELECT state,lease_id,lease_owner_id,lease_expires_at
                   FROM goals WHERE id=? AND conversation_id=?""",
                (subject_id, subject_conversation_id or security_context.conversation_id),
            ).fetchone()
        if not row:
            raise PermissionError("Goal principal no longer exists in this conversation")
        if allow_waiting_approval and row["state"] == "WAITING_APPROVAL":
            return
        expires = float(row["lease_expires_at"] or 0.0)
        if (
            row["state"] != "RUNNING"
            or row["lease_id"] != token
            or row["lease_owner_id"] != owner
            or expires <= time.time()
        ):
            raise PermissionError("Goal scheduler lease lost; tool execution fenced")

    @staticmethod
    def _post_edit_paths(tool_name: str, result: ToolResult) -> list[str]:
        metadata = dict(result.metadata or {})
        paths: list[str] = []
        if tool_name == "write_file" and metadata.get("path"):
            paths.append(str(metadata["path"]))
        if tool_name == "apply_patch":
            edit_result = metadata.get("edit_result")
            if edit_result is not None:
                paths.extend(
                    str(path)
                    for path in (
                        list(getattr(edit_result, "applied_files", None) or [])
                        + list(getattr(edit_result, "created_files", None) or [])
                    )
                )
        return list(dict.fromkeys(path for path in paths if path))

    def _apply_post_edit_gate(
        self,
        tool_name: str,
        result: ToolResult,
        *,
        workspace_id: str,
        conversation_id: str,
    ) -> ToolResult:
        if not result.success or tool_name not in {"write_file", "apply_patch"}:
            return result
        paths = self._post_edit_paths(tool_name, result)
        if not paths:
            return result

        report = self.post_edit_validator.validate_paths(paths)
        result.metadata = {
            **dict(result.metadata or {}),
            "post_edit_gate": report.as_dict(),
        }
        if report.ok:
            return result

        reverted = None
        try:
            reverted = self.applier.tracker.revert_last_changeset(
                conversation_id=conversation_id,
                workspace_id=workspace_id,
            )
            self._refresh_index(paths)
        except Exception as exc:
            return ToolResult(
                False,
                "",
                (
                    "Post-edit validation failed and automatic rollback also "
                    f"failed: {exc}"
                ),
                metadata={
                    **dict(result.metadata or {}),
                    "post_edit_rollback_failed": True,
                },
            )

        failures = [
            f"{item.path} [{item.validator}]: {item.message}"
            for item in report.diagnostics
            if not item.ok
        ]
        return ToolResult(
            False,
            "",
            "Post-edit validation failed; changes were reverted. "
            + " | ".join(failures[:8]),
            metadata={
                **dict(result.metadata or {}),
                "post_edit_rolled_back": bool(reverted),
                "changed_paths": paths,
            },
        )

    @staticmethod
    def _gain_estimated_tokens(byte_count: int) -> int:
        return (max(0, int(byte_count or 0)) + 3) // 4

    def _record_tool_gain(
        self,
        tool_name: str,
        result: ToolResult,
        *,
        turn_id: str,
        conversation_id: str,
        duration_ms: float,
        started_at: float,
    ) -> None:
        collector = self.metrics_collector
        if collector is None:
            return

        metadata = dict(result.metadata or {})
        context_avoidance = int(metadata.get("context_avoidance_tokens", 0) or 0)
        delegated_runtime = (
            tool_name == "kitt_runtime" and metadata.get("effective_tool_name")
        )
        # Delegated SafeRuntime calls already pass through execute_tool() for the
        # effective tool. Only record the outer layer when ACI/dedup avoided
        # additional model-visible context.
        if delegated_runtime and context_avoidance <= 0:
            return

        metric_name = tool_name
        aci_only = False
        if tool_name == "kitt_runtime":
            operation = str(metadata.get("operation") or tool_name)
            if delegated_runtime:
                metric_name = f"aci:{operation}"
                aci_only = True
            else:
                metric_name = operation

        visible = str(result.output or result.error or "")
        visible_bytes = len(visible.encode("utf-8"))
        output_tokens = self._gain_estimated_tokens(visible_bytes)

        raw_tokens = (
            output_tokens + context_avoidance
            if aci_only
            else output_tokens
        )
        if not aci_only:
            raw_total_bytes = metadata.get("raw_total_bytes")
            if isinstance(raw_total_bytes, (int, float)) and raw_total_bytes >= 0:
                raw_tokens = max(raw_tokens, self._gain_estimated_tokens(int(raw_total_bytes)))

            raw_estimated = metadata.get("raw_estimated_tokens")
            if isinstance(raw_estimated, (int, float)) and raw_estimated >= 0:
                raw_tokens = max(raw_tokens, int(raw_estimated))

            known_saved = metadata.get("tokens_saved")
            if isinstance(known_saved, (int, float)) and known_saved > 0:
                raw_tokens = max(raw_tokens, output_tokens + int(known_saved))

            # Search/native retrieval can know how many matches were omitted without
            # materializing them. Eight tokens/match is a deliberately conservative
            # lower-bound estimate and avoids an expensive second repository scan.
            omitted_matches = metadata.get("omitted_matches")
            if isinstance(omitted_matches, (int, float)) and omitted_matches > 0:
                raw_tokens = max(raw_tokens, output_tokens + (int(omitted_matches) * 8))

        from kitt.metrics.models import ToolGainMetrics

        collector.record_tool_gain(
            ToolGainMetrics(
                turn_id=turn_id,
                conversation_id=conversation_id,
                tool_name=metric_name,
                raw_tokens=raw_tokens,
                output_tokens=output_tokens,
                duration_ms=max(0.0, duration_ms),
                timestamp=started_at,
                family=str(metadata.get("output_family") or ""),
                backend=str(metadata.get("backend") or metadata.get("method") or ""),
                estimate_kind="estimated",
            )
        )

    def _fence_child_mutation(
        self,
        tool_name: str,
        args: dict,
        security_context,
    ) -> dict[str, Any]:
        coordinator = getattr(self, "coordinator", None)
        if (
            coordinator is None
            or security_context is None
            or str(getattr(security_context, "principal_type", "")).upper()
            != "CHILD"
        ):
            return {}

        paths: list[str] = []
        if tool_name in {"write_file", "create_directory"}:
            target = args.get("path") or args.get("file")
            if target:
                paths.append(str(target))
        elif tool_name == "apply_patch":
            try:
                blocks = self.parser.parse(str(args.get("patch", "") or ""))
            except Exception as exc:
                raise ValueError(
                    "Child patch could not be parsed for mutation fencing"
                ) from exc
            paths.extend(
                str(block.file_path)
                for block in blocks
                if str(getattr(block, "file_path", "") or "").strip()
            )
        elif tool_name == "run_command":
            scope = getattr(security_context, "path_scope", None)
            paths.extend(sorted(scope) if scope else ["."])

        paths = list(dict.fromkeys(path for path in paths if path.strip()))
        if not paths:
            return {}
        owner_id = str(getattr(security_context, "principal_id", "") or "").strip()
        if not owner_id:
            raise PermissionError("Child mutation is missing coordination identity")

        grants = coordinator.claim_paths(
            paths,
            owner_id,
            f"{tool_name} mutation",
            wait_timeout=8.0,
        )
        return {
            "coordination": {
                "owner_id": owner_id,
                "resources": [grant.resource_id for grant in grants],
                "mode": "WRITE",
            }
        }

    def execute_tool(
        self,
        tool_name: str,
        args: dict = None,
        turn_id: str = "default_turn",
        conversation_id: str = "default_conv",
        workspace_id: str = "default_ws",
        enabled_tools: Optional[list] = None,
        grant: Optional[ApprovalGrant] = None,
        expected_approval_id: Optional[str] = None,
        origin: str = "MODEL",
        security_context=None,
        automatic_budget_reserved: bool = False,
        verified_content_hash: str | None = None,
    ) -> ToolResult:
        args = args or {}
        if verified_content_hash is not None and (
            tool_name != "write_file" or origin != "SCHEDULE"
            or getattr(security_context, "principal_type", None) != "GOAL"
            or not getattr(security_context, "fencing_token", None)
            or not getattr(security_context, "fencing_owner_id", None)
            or not re.fullmatch(r"[0-9a-f]{64}", str(args.get("expected_content_hash") or ""))
            or not re.fullmatch(r"[0-9a-f]{64}", str(verified_content_hash))
            or grant is not None
        ):
            return ToolResult(False, "", "Verified write requires a fenced goal and original hash.")
        if workspace_id == "default_ws" and self.workspace_id:
            workspace_id = self.workspace_id

        if security_context is not None:
            try:
                security_context.assert_scope(workspace_id, conversation_id)
            except PermissionError as exc:
                return ToolResult(False, "", str(exc))

            from kitt.security.capabilities import CAP_MCP_CALL, TOOL_TO_CAPABILITY

            required_capability = TOOL_TO_CAPABILITY.get(tool_name)
            custom = self._custom_tools.get(tool_name)
            if custom and str(custom.get("owner") or "").startswith("mcp:"):
                required_capability = CAP_MCP_CALL
            if required_capability and not security_context.has_capability(required_capability):
                return ToolResult(
                    False,
                    "",
                    f"Capability '{required_capability}' required for tool '{tool_name}' (fail-closed).",
                )
            if (
                custom
                and security_context.is_path_scoped
                and not bool(custom.get("scope_aware"))
            ):
                return ToolResult(
                    False,
                    "",
                    f"Custom tool '{tool_name}' is not declared path-scope aware.",
                )

        if enabled_tools is not None and tool_name not in enabled_tools:
            return ToolResult(
                False,
                "",
                f"Tool '{tool_name}' is not enabled in ContextPlan.",
            )

        from kitt.security.external_files import (
            EXTERNAL_FILE_WRITE_TOOL, execute_external_file, requested_external_file,
            execute_external_shell_reads, external_read_plan,
        )

        if tool_name == "run_command":
            try:
                if (reads := external_read_plan(self.root_path, args)) is not None:
                    require_workspace_path(self.root_path, args.get("cwd"))
                    self._validate_goal_fence(security_context)
                    return execute_external_shell_reads(
                        self, reads, context=security_context, turn_id=turn_id,
                        conversation_id=conversation_id, workspace_id=workspace_id,
                    )
            except WorkspaceScopeRequired as exc:
                return ToolResult(False, "", str(exc), metadata=exc.metadata)
            except (ValueError, PermissionError, OSError) as exc:
                return ToolResult(False, "", f"External file access refused: {exc}")

        if tool_name in {"read_file", "write_file", EXTERNAL_FILE_WRITE_TOOL}:
            try:
                target = requested_external_file(self.root_path, args.get("path"))
                if target is not None:
                    if verified_content_hash is not None:
                        return ToolResult(False, "", "Verified write must stay inside the workspace.")
                    self._validate_goal_fence(security_context, allow_waiting_approval=grant is not None)
                    return execute_external_file(
                        self, tool_name, target, args, context=security_context, grant=grant,
                        expected_approval_id=expected_approval_id, turn_id=turn_id,
                        conversation_id=conversation_id, workspace_id=workspace_id,
                    )
                if tool_name == EXTERNAL_FILE_WRITE_TOOL:
                    return ToolResult(False, "", "External approval requires its exact absolute file path.")
            except (ValueError, PermissionError, OSError) as exc:
                return ToolResult(False, "", f"External file access refused: {exc}")

        try:
            check_requested_workspace_paths(self.root_path, tool_name, args)
        except WorkspaceScopeRequired as exc:
            return ToolResult(False, "", str(exc), metadata=exc.metadata)
        except PermissionError as exc:
            return ToolResult(False, "", str(exc))

        control_paths: tuple[str, ...] = ()
        if tool_name in {"write_file", "create_directory"}:
            from kitt.security.control_plane import control_plane_paths

            target = args.get("path") or args.get("file")
            control_paths = control_plane_paths([target])
        elif tool_name == "apply_patch":
            from kitt.security.control_plane import control_plane_paths

            try:
                blocks = self.parser.parse(str(args.get("patch", "") or ""))
            except Exception:
                blocks = []
            try:
                for block in blocks:
                    require_workspace_path(self.root_path, block.file_path)
            except WorkspaceScopeRequired as exc:
                return ToolResult(False, "", str(exc), metadata=exc.metadata)
            except PermissionError as exc:
                return ToolResult(False, "", str(exc))
            control_paths = control_plane_paths(block.file_path for block in blocks)

        network_requested = False
        if tool_name == "run_command":
            try:
                self.process_runner.validate_cwd(args.get("cwd"))
            except (FileNotFoundError, NotADirectoryError, PermissionError, OSError, ValueError) as exc:
                return ToolResult(False, "", f"Command preflight failed: {exc}")
            network_requested = args.get("network", False)
            if not isinstance(network_requested, bool):
                return ToolResult(
                    False,
                    "",
                    "process.run network must be a boolean when provided.",
                )

        executable_identity = None
        if security_context is not None:
            executable_identity = (
                f"{security_context.principal_type}:"
                f"{security_context.principal_id}"
            )
        permission = self.policy.evaluate_tool(
            tool_name,
            args,
            origin=origin,
            conversation_id=conversation_id,
            workspace_id=workspace_id,
            executable_identity=executable_identity,
        )
        logger.debug(
            "policy tool=%s decision=%s origin=%s autonomy=%s grant=%s approval_id=%s hash=%s",
            tool_name,
            permission,
            origin,
            getattr(getattr(self.policy, "autonomy", None), "level", "supervised"),
            grant is not None,
            expected_approval_id or "-",
            self.policy.generate_action_hash(tool_name, args)[:12],
        )
        approval_validated = False
        if permission == "DENY":
            logger.debug("policy DENY enforced tool=%s", tool_name)
            return ToolResult(
                False,
                "",
                f"Execution denied by PolicyEngine for tool '{tool_name}'.",
            )

        # Any supplied grant is authority-bearing input. Most tools validate and
        # consume it immediately. SafeRuntime is a broker, however: approvals for
        # kitt_runtime operations are intentionally bound to the exact effective
        # tool (for example process.run -> run_command), not to the wrapper hash.
        # In that case verify the binding here without consuming the nonce, then
        # let the nested ToolRegistry invocation perform the authoritative
        # validate-and-consume exactly once.
        delegated_runtime_grant = False
        direct_runtime_grant = False
        if grant is not None and tool_name == "kitt_runtime":
            runtime_operation = str(args.get("operation") or "")
            runtime_args = args.get("arguments")
            if isinstance(runtime_args, dict):
                from kitt.runtime.operations import OPERATION_SPECS

                runtime_spec = OPERATION_SPECS.get(runtime_operation)
                delegated_tool = (
                    runtime_spec.resume_tool_name
                    if runtime_spec is not None
                    else None
                )
                if runtime_spec is not None and runtime_operation in {"repo.edit_symbol", "project.prepare"}:
                    # These host executors consume their exact action-bound
                    # grants themselves; do not route them to a raw tool.
                    delegated_tool = runtime_spec.policy_tool_action
                if delegated_tool:
                    delegated_hash = self.policy.generate_action_hash(
                        delegated_tool, runtime_args
                    )
                    delegated_runtime_grant = bool(
                        grant.action_hash == delegated_hash
                        and grant.turn_id == turn_id
                        and grant.conversation_id == conversation_id
                        and grant.workspace_id == workspace_id
                        and time.time() <= grant.expires_at
                        and not self.approval_manager.is_nonce_used(grant.nonce)
                        and (
                            expected_approval_id is None
                            or grant.approval_id == expected_approval_id
                        )
                    )
                    direct_runtime_grant = delegated_runtime_grant and runtime_operation in {"repo.edit_symbol", "project.prepare"}
                    if not delegated_runtime_grant:
                        return ToolResult(
                            False,
                            "",
                            "Approval grant is invalid, expired, mismatched, or already consumed.",
                            requires_approval=True,
                        )

        if grant is not None and not delegated_runtime_grant:
            expected_hash = self.policy.generate_action_hash(tool_name, args)
            approval_validated = self.approval_manager.validate_and_consume(
                grant,
                expected_hash,
                turn_id,
                conversation_id,
                workspace_id,
                expected_approval_id=expected_approval_id,
            )
            if not approval_validated:
                return ToolResult(
                    False,
                    "",
                    "Approval grant is invalid, expired, mismatched, or already consumed.",
                    requires_approval=True,
                )

        control_plane_gate = None
        if control_paths:
            from kitt.security.capabilities import CAP_CONTROL_PLANE_WRITE

            has_control_plane_capability = bool(
                security_context is not None
                and security_context.has_capability(CAP_CONTROL_PLANE_WRITE)
            )
            if not has_control_plane_capability and permission != "DENY":
                permission = "ASK"
                control_plane_gate = {
                    "paths": list(control_paths),
                    "required_capability": CAP_CONTROL_PLANE_WRITE,
                    "reason": (
                        "KITT control-plane mutation requires dedicated authority "
                        "or exact single-use approval"
                    ),
                }

        network_gate = None
        if tool_name == "run_command" and network_requested:
            from kitt.security.capabilities import CAP_NETWORK_ACCESS

            has_network_capability = bool(
                security_context is not None
                and security_context.has_capability(CAP_NETWORK_ACCESS)
            )
            from kitt.security.autonomous_git_fetch import may_fetch_public_git_source

            trusted_git_fetch = (
                security_context is not None
                and may_fetch_public_git_source(
                    args,
                    policy=self.policy,
                    security_context=security_context,
                    process_runner=self.process_runner,
                    origin=origin,
                )
            )
            if not has_network_capability and not trusted_git_fetch and permission != "DENY":
                permission = "ASK"
                network_gate = {
                    "requested": True,
                    "required_capability": CAP_NETWORK_ACCESS,
                    "reason": (
                        "process network access requires CAP_NETWORK_ACCESS "
                        "or exact single-use approval"
                    ),
                }

        auto_review = None
        if (
            permission == "ASK"
            and grant is None
            and control_plane_gate is None
            and network_gate is None
        ):
            review_profile = (
                "workspace-write+network"
                if network_requested
                else "workspace-write"
            )
            sandbox_strong = bool(
                tool_name == "run_command"
                and self.process_runner.sandbox.is_strong_available(review_profile)
            )
            auto_review = self.policy.review_ask_action(
                tool_name,
                args,
                permission=permission,
                origin=origin,
                sandbox_strong=sandbox_strong,
                network_requested=network_requested,
                control_plane_elevation=bool(control_plane_gate),
            )
            if auto_review.decision == "DENY":
                return ToolResult(
                    False,
                    "",
                    f"Execution denied by pre-execution review for tool '{tool_name}'.",
                    metadata={"auto_review": auto_review.to_dict()},
                )
            if auto_review.allowed:
                permission = "ALLOW"

        sandbox_gate = None
        if (
            tool_name == "run_command"
            and permission == "ALLOW"
            and grant is None
        ):
            # Autonomy is the authority for ordinary command approval. In
            # allow-all/autonomous mode an unavailable strong sandbox must not
            # silently demote an already-ALLOW decision back to ASK. Dangerous
            # argv stays DENY in PolicyEngine, while network/control-plane
            # elevation is handled by the explicit gates above.
            profile = (
                "workspace-write+network"
                if network_requested
                else "workspace-write"
            )
            if not self.process_runner.sandbox.is_strong_available(profile):
                sandbox_gate = {
                    "profile": profile,
                    "backend": "best-available",
                    "strong": False,
                    "reason": "autonomous command uses best available sandbox",
                }

        budget_reservation = None
        if (
            permission == "ALLOW"
            and grant is None
            and not automatic_budget_reserved
        ):
            custom_metadata = self._custom_tools.get(tool_name) or {}
            zero_risk_read = bool(
                custom_metadata.get("trusted_read_only")
            )
            budget_reservation = self.policy.reserve_automatic_action(
                tool_name,
                turn_id=turn_id,
                conversation_id=conversation_id,
                origin=origin,
                risk_cost=0 if zero_risk_read else None,
            )
            if not budget_reservation.allowed:
                permission = "ASK"
                logger.info(
                    "automatic risk budget exhausted tool=%s turn=%s reason=%s "
                    "risk=%s/%s actions=%s/%s",
                    tool_name,
                    turn_id,
                    budget_reservation.reason,
                    budget_reservation.risk_used,
                    budget_reservation.max_risk,
                    budget_reservation.actions_used,
                    budget_reservation.max_actions,
                )

        if permission == "ASK":
            valid = approval_validated
            if not valid:
                expected_hash = self.policy.generate_action_hash(tool_name, args)
                valid = self.approval_manager.validate_and_consume(
                    grant,
                    expected_hash,
                    turn_id,
                    conversation_id,
                    workspace_id,
                    expected_approval_id=expected_approval_id,
                )
            if not valid:
                approval_metadata = {}
                if budget_reservation is not None:
                    approval_metadata["risk_budget"] = budget_reservation.to_dict()
                if sandbox_gate is not None:
                    approval_metadata["sandbox"] = sandbox_gate
                if network_gate is not None:
                    approval_metadata["network"] = network_gate
                if control_plane_gate is not None:
                    approval_metadata["control_plane"] = control_plane_gate
                if auto_review is not None:
                    approval_metadata["auto_review"] = auto_review.to_dict()
                return ToolResult(
                    False,
                    "",
                    f"Tool '{tool_name}' requires explicit user confirmation (ASK policy).",
                    requires_approval=True,
                    metadata=approval_metadata,
                )
            approval_validated = True

        try:
            self._validate_goal_fence(
                security_context,
                allow_waiting_approval=approval_validated or direct_runtime_grant,
            )
        except PermissionError as exc:
            return ToolResult(False, "", str(exc))

        handler_args = dict(args)
        if (
            tool_name == "apply_patch"
            and security_context is not None
            and getattr(security_context, "approval_integrity", None) is not None
        ):
            # The integrity manifest is deliberately injected only after the
            # approval hash has been validated, so it cannot change the action
            # the user approved.
            from kitt.tools.handlers.system import PATCH_INTEGRITY_KEY

            handler_args[PATCH_INTEGRITY_KEY] = dict(
                security_context.approval_integrity
            )

        context = ToolContext(
            registry=self,
            turn_id=turn_id,
            conversation_id=conversation_id,
            workspace_id=workspace_id,
            origin=origin,
            security_context=security_context,
            approval_grant=grant,
            expected_approval_id=expected_approval_id,
            verified_content_hash=verified_content_hash,
        )
        handler = self._handlers.get(tool_name)
        if not handler:
            return ToolResult(False, "", f"Tool '{tool_name}' execution not implemented.")

        try:
            coordination_metadata = self._fence_child_mutation(
                tool_name,
                handler_args,
                security_context,
            )
        except Exception as exc:
            from kitt.native.coordinator import CoordinationConflict

            if isinstance(exc, CoordinationConflict):
                return ToolResult(
                    False,
                    "",
                    f"Child mutation coordination conflict: {exc}",
                    metadata={
                        "coordination": {
                            "state": "blocked",
                            "tool": tool_name,
                        }
                    },
                )
            return ToolResult(
                False,
                "",
                f"Child mutation coordination failed: {exc}",
            )

        started_at = time.time()
        started_perf = time.perf_counter()
        try:
            result = handler.execute(handler_args, context)
            if coordination_metadata:
                result.metadata = {
                    **dict(result.metadata or {}),
                    **coordination_metadata,
                }
            if auto_review is not None:
                result.metadata = {
                    **dict(result.metadata or {}),
                    "auto_review": auto_review.to_dict(),
                }
            if budget_reservation is not None and budget_reservation.reserved:
                result.metadata = {
                    **dict(result.metadata or {}),
                    "risk_budget": budget_reservation.to_dict(),
                }
            result = self._apply_post_edit_gate(
                tool_name,
                result,
                workspace_id=workspace_id,
                conversation_id=conversation_id,
            )
            duration_ms = (time.perf_counter() - started_perf) * 1000.0
            self._record_tool_gain(
                tool_name,
                result,
                turn_id=turn_id,
                conversation_id=conversation_id,
                duration_ms=duration_ms,
                started_at=started_at,
            )
            if result.success and grant is not None and security_context is not None:
                self._record_approved_principal_continuation(
                    security_context, turn_id, result
                )
            return result
        except WorkspaceScopeRequired as exc:
            return ToolResult(False, "", str(exc), metadata=exc.metadata)
        except Exception as exc:
            return ToolResult(False, "", f"Tool error: {exc}")

    @staticmethod
    def _format_repository_map(mode: str, rows: List[Dict[str, Any]]) -> str:
        if mode == "workspace":
            return "\n".join(
                f"{row['root_path']} | {row['kind']} | manifest={row['manifest_path'] or '-'} | files={row['files']}"
                for row in rows
            )
        if mode == "module":
            return "\n".join(
                f"{row['path']} | symbols={row['symbols']}" for row in rows
            )
        if mode == "symbol":
            return "\n".join(
                f"{row['path']}:{row['start_line']}-{row['end_line']} | {row['kind']} | {row['signature'] or row['name']}"
                for row in rows
            )
        if mode == "impact":
            return "\n".join(
                f"{row['source']} -> {row['target']} | {row['kind']} | weight={row['weight']}"
                for row in rows
            )
        return "\n".join(str(row) for row in rows)
