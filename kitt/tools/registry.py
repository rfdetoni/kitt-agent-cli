from __future__ import annotations

from kitt.security.workspace_scope import WorkspaceScopeRequired, check_requested_workspace_paths
from kitt.tools import registry_core as _core

# Read the exact extended registry executed by SafeRuntime, not only its base.
# Otherwise model-facing schemas silently omit supported bounded host operations.
from kitt.runtime.operations import OPERATION_SPECS, model_visible_operation_names


ToolResult = _core.ToolResult


# Only these host operations exclusively delegate one file mutation. The
# concrete tool owns its lifecycle, including when the broker decodes args.
_RUNTIME_FILE_MUTATION_DELEGATES = {
    "repo.write_file": "write_file",
    "patch.apply": "apply_patch",
    "repo.create_directory": "create_directory",
}


def runtime_operation_names() -> tuple[str, ...]:
    """Return the live, authoritative KITT runtime operation catalog."""
    return model_visible_operation_names()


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
                tool["description"] = (
                    "Workspace runtime. Start with repo.read, repo.list, repo.search, "
                    "repo.batch_read, patch.apply, repo.write_file, process.run. "
                    "Discover other operations and schemas using runtime.capabilities. "
                    "Arguments follow the discovered operation schema. Host policy authorizes every call."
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
                router = getattr(getattr(self, "_processor", None), "router", None)
                if router is None:
                    router = TaskRouter(root_dir=str(self.root_path))
                selection = AgentModelRouter(router).resolve(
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
                try:
                    check_requested_workspace_paths(self.root_path, tool_name, normalized_args)
                except WorkspaceScopeRequired as exc:
                    return ToolResult(False, "", str(exc), metadata=exc.metadata)
                except PermissionError as exc:
                    return ToolResult(False, "", str(exc))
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

            delegate_owns_mutation = False
            if tool_name == "kitt_runtime" and type(self._handlers.get(tool_name)) is _core.SafeRuntimeHandler:
                operation = str(normalized_args.get("operation") or "").strip()
                concrete = _RUNTIME_FILE_MUTATION_DELEGATES.get(operation)
                spec = OPERATION_SPECS.get(operation)
                delegate_owns_mutation = (
                    concrete is not None and spec is not None and spec.resume_tool_name == concrete
                )
            return execute_tool_with_engineering(
                processor,
                self,
                super().execute_tool,
                tool_name,
                normalized_args,
                *positional,
                delegate_owns_mutation=delegate_owns_mutation,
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
