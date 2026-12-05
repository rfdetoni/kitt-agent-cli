from __future__ import annotations

from kitt.tools import registry_core as _core

# Read the exact extended registry executed by SafeRuntime, not only its base.
# Otherwise model-facing schemas silently omit supported bounded host operations.
from kitt.runtime.safe_runtime import OPERATION_SPECS


ToolResult = _core.ToolResult


def runtime_operation_names() -> tuple[str, ...]:
    """Return the live, authoritative KITT runtime operation catalog."""
    return tuple(sorted(str(name) for name in OPERATION_SPECS))


def compact_runtime_operation_catalog() -> str:
    """Encode the live operation catalog compactly without losing exact names."""
    grouped: dict[str, list[str]] = {}
    literals: list[str] = []
    for name in runtime_operation_names():
        namespace, separator, operation = name.partition(".")
        if separator:
            grouped.setdefault(namespace, []).append(operation)
        else:
            literals.append(name)
    parts: list[str] = []
    for namespace in sorted(grouped):
        operations = sorted(grouped[namespace])
        parts.append(
            f"{namespace}.{operations[0]}" if len(operations) == 1
            else f"{namespace}.{{{','.join(operations)}}}"
        )
    parts.extend(sorted(literals))
    return ";".join(parts)


class ToolRegistry(_core.ToolRegistry):
    """Stable registry facade and model-facing Agent Computer Interface."""

    @staticmethod
    def runtime_operation_names() -> tuple[str, ...]:
        return runtime_operation_names()

    def attach_processor(self, processor):
        result = super().attach_processor(processor)
        from kitt.core.agent_runtime import install_agent_engineering
        from kitt.core.completion_guard import install_completion_guard

        install_agent_engineering(processor, self)
        install_completion_guard(processor, self)
        return result

    def get_tool_definitions(self, enabled_tools=None):
        tools = super().get_tool_definitions(enabled_tools)
        from kitt.security.workspace_file_surface import enabled, TOOLS
        if enabled(getattr(self, "runtime_config", None)):
            tools = [tool for tool in tools if tool.get("name") in TOOLS]
        for tool in tools:
            if tool.get("name") == "child_spawn":
                args = dict(tool.get("args") or {})
                args["backend"] = (
                    "optional explicit external backend: "
                    "codex|claude|opencode|aider|gemini|openhands|prime"
                )
                args["agent_profile"] = "optional trusted Agent Manager profile id (see agents.list)"
                tool["args"] = args
            elif tool.get("name") == "kitt_runtime":
                # Keep the model-visible composite tool intentionally small.
                # Native adapters derive the exact operation enum structurally from
                # OPERATION_SPECS; do not duplicate that authority in prompt text.
                # Retain only the mutation guidance
                # that prevents common misrouting (artifact storage vs workspace
                # writes, or unified diff vs SEARCH/REPLACE patches).
                sandbox = getattr(getattr(self, "process_runner", None), "sandbox", None)
                strong_available = bool(
                    sandbox is not None and sandbox.is_strong_available("workspace-write")
                )
                sandbox_note = (
                    " Host process sandbox UNAVAILABLE (requires functional bubblewrap>=0.12); "
                    "do not retry process.run unchanged or bypass host isolation; "
                    "workspace file tools remain independently available. "
                    + (
                        sandbox.bubblewrap_diagnostic()
                        if sandbox is not None and hasattr(sandbox, "bubblewrap_diagnostic")
                        else ""
                    )
                    if not strong_available else ""
                )
                tool["description"] = (
                    "Safe runtime. process.run {argv:[...],cwd?,timeout_seconds?,network?:bool=false}; "
                    "argv-only/no shell; for autonomous public Git checkout use "
                    "repo.create_directory then direct argv ['git','init'] and one "
                    "argv ['git','clone',HTTPS_URL,DEST] per call (network:true,cwd:project); "
                    "never use bash -c or chained Git commands; "
                    "for independent read/search/list calls use "
                    "repo.batch_read {calls:[{id,operation,arguments:{path}}]} (max 8); "
                    "batch can partially fail; reuse successful entries and retry only failed IDs. "
                    "batch never permits writes; for independent read-only multi-step searches "
                    "use flow.execute {steps:[{id,operation,arguments}],parallel:true,max_tokens:1200}, "
                    "or program.execute for bounded read-only repetition; never use these for writes. "
                    "Prefer repo.context_map/inspect_symbol/read_symbol/references when native "
                    "code indexing is available; use handles.resolve for existing context handles, "
                    "memory.query for stored project findings before rereading unchanged files. "
                    "handles.resolve requires arguments:{handle:\"ctx:file:path:1-50\"}; "
                    "do not repeat unchanged repo.read results; use supplied context handles. "
                    "plan.inspect/plan.next inspect orchestrator task IDs such as T01; "
                    "goal.inspect requires a persisted goal_id, never T01. "
                    "For focused tests use test.run {paths:[...],dry_run?:bool}; "
                    "for Git stage/commit use git.action {action:status|diff|stage|commit,paths?,message?,dry_run?}; "
                    "or direct process.run argv:['git',...]; do NOT use python3 -c/subprocess/shell wrappers "
                    "around Git mutations because .git is read-only to other executables in strong sandbox. "
                    "Do not retry wrapped Git on EROFS; report BLOCKED_ENV if direct, policy-checked Git fails. "
                    "Both still require host process permissions and sandbox. "
                    "Discover registered MCP tools with mcp.discover {query?,server_id?,limit?} "
                    "before mcp.call (never bypass host authority). "
                    "file edits use repo.write_file or patch.apply; "
                    "patch.apply accepts SEARCH/REPLACE, unified diff, or *** Begin Patch (Update File only); "
                    "sandbox.python {code,inputs?,result_var?} runs AST-only compute, "
                    "no imports/files/network/shell." + sandbox_note
                )
                tool["args"] = {
                    "operation": "runtime operation",
                    "arguments": {
                        "type": "object",
                        "description": "Operation args; process.run never accepts command/cmd/args.",
                    },
                }
        return tools

    def execute_tool(self, tool_name, args=None, *positional, **kwargs):
        """Run one canonical policy-governed tool execution path."""
        if args is not None and not isinstance(args, dict):
            return ToolResult(False, "", f"Invalid arguments for {tool_name}: expected an object.")
        normalized_args = args or {}
        from kitt.security.workspace_file_surface import enabled, validate_tool
        if enabled(getattr(self, "runtime_config", None)):
            try:
                validate_tool(self.root_path, tool_name, normalized_args)
            except (ValueError, OSError, TypeError) as exc:
                return ToolResult(False, "", str(exc))
        if tool_name == "child_spawn" and normalized_args.get("agent_profile"):
            agent_registry = getattr(self, "agent_registry", None)
            if agent_registry is None:
                return ToolResult(False, "", "Specialist AgentRegistry unavailable")
            try:
                specialist = agent_registry.find(str(normalized_args["agent_profile"]))
                paths = normalized_args.get("allowed_paths") or ()
                if not isinstance(paths, (list, tuple)) or not all(isinstance(p, str) for p in paths):
                    raise ValueError("allowed_paths must be an array of path strings")
                profile_args = specialist.spawn_args(
                    str(normalized_args.get("task") or ""), paths=tuple(paths),
                )
                name = str(normalized_args.get("name") or specialist.id).strip()
                if name:
                    profile_args["name"] = name[:100]
                # A caller may narrow but never enlarge a persona's budget.
                for key in ("token_budget", "timeout_seconds"):
                    if key in normalized_args:
                        profile_args[key] = min(profile_args[key], int(normalized_args[key]))
                from kitt.agents.model_router import (
                    AgentModelRouter, AgentModelStore,
                )
                from kitt.router.router import TaskRouter
                from kitt.core.runtime_config import RuntimeConfig
                store = AgentModelStore(self.root_path)
                policy = store.load().get(specialist.id, specialist.llm)
                selection = AgentModelRouter(TaskRouter(root_dir=str(self.root_path))).resolve(
                    specialist.role, policy, privacy_mode=getattr(
                        getattr(self, "runtime_config", None),
                        "privacy_mode", RuntimeConfig.from_env().privacy_mode,
                    ),
                )
                profile_args["agent_profile"] = specialist.id
                profile_args["agent_model_route"] = selection
                normalized_args = profile_args
            except (ValueError, TypeError, OverflowError, PermissionError, OSError) as exc:
                return ToolResult(False, "", f"Invalid specialist delegation: {exc}")
        if tool_name == "run_command":
            argv = normalized_args.get("argv")
            if self.policy.evaluate_argv(argv) == "DENY":
                # Allow All removes routine approval prompts, not process
                # sandbox/path-scope or shell-execution restrictions.
                reason = "Use a direct executable and argv; shell wrappers and unsafe paths are forbidden."
                if not isinstance(argv, (list, tuple)) or not argv:
                    reason = "Expected argv as a non-empty list of executable and argument strings."
                return ToolResult(
                    False,
                    "",
                    f"Execution denied by PolicyEngine for tool 'run_command'. {reason}",
                )

        processor = getattr(self, "_processor", None)
        if (
            processor is not None
            and getattr(processor, "_agent_engineering_installed", False)
        ):
            from kitt.core.agent_runtime import execute_tool_with_engineering

            return execute_tool_with_engineering(
                processor,
                self,
                super().execute_tool,
                tool_name,
                normalized_args,
                *positional,
                **kwargs,
            )
        return super().execute_tool(
            tool_name,
            normalized_args,
            *positional,
            **kwargs,
        )


def __getattr__(name: str):
    try:
        return getattr(_core, name)
    except AttributeError as exc:
        raise AttributeError(name) from exc


__all__ = ["ToolRegistry", "ToolResult", "runtime_operation_names", "compact_runtime_operation_catalog"]
