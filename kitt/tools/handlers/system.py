"""System, execution, patch, and git tool handlers."""
from __future__ import annotations

from typing import Any, Dict

from kitt.security.execution_sandbox import SandboxUnavailable
from kitt.tools.handlers import ToolContext
from kitt.runtime.argument_contracts import (
    MAX_OUTPUT_TOKENS,
    MIN_OUTPUT_TOKENS,
    PROCESS_DEFAULT_TIMEOUT_SECONDS,
    PROCESS_MAX_TIMEOUT_SECONDS,
    PROCESS_MIN_TIMEOUT_SECONDS,
)


PATCH_INTEGRITY_KEY = "__kitt_patch_integrity__"


def _scoped_relative_path(ctx: ToolContext, relative_path: str) -> str:
    is_safe, target, error = ctx.registry.path_policy.validate_path(relative_path)
    if not is_safe or not target:
        raise PermissionError(error or "Access outside workspace denied.")
    resolved_relative = str(target.relative_to(ctx.registry.root_path))
    if ctx.security_context is not None:
        ctx.security_context.assert_path_allowed(resolved_relative)
    return resolved_relative


def _token_budget(args: Dict[str, Any], default: int) -> int:
    return max(MIN_OUTPUT_TOKENS, min(int(args.get("max_tokens", default) or default), MAX_OUTPUT_TOKENS))


def _optimized_process_output(ctx: ToolContext, argv: list[str], result, token_budget: int):
    from kitt.runtime.output_retention import normalize_terminal_output
    from kitt.validation.process_diagnostics import diagnostic_read_scope, source_diagnostics

    root = getattr(ctx.registry, "root_path", None)
    diagnostics = (
        source_diagnostics(
            result.stdout, result.stderr, root,
            repository_index=getattr(ctx.registry, "repository_index", None),
            path_allowed=diagnostic_read_scope(ctx.registry, ctx.security_context),
        )
        if root is not None and result.returncode and (result.stdout or result.stderr) else []
    )
    optimizer = getattr(ctx.registry, "output_optimizer", None)
    if optimizer is None:
        from kitt.native.fallback import compress_output

        compressed = compress_output(
            argv, result.stdout, result.stderr, result.returncode, token_budget=token_budget
        )
        output = normalize_terminal_output(str(compressed.get("output") or ""))
        changed = bool(compressed.get("changed"))
        meta = {
            "output_family": compressed.get("family", "generic"),
            "omitted_lines": compressed.get("omitted_lines", 0),
        } if changed else {}
        if diagnostics:
            meta["compiler_diagnostics"] = diagnostics
        return output, meta, changed

    raw_total_bytes = (
        result.stdout_total_bytes
        + result.stderr_total_bytes
        + (1 if result.stdout_total_bytes and result.stderr_total_bytes else 0)
    )
    optimized = optimizer.optimize(
        argv,
        result.stdout,
        result.stderr,
        result.returncode,
        artifact_store=getattr(ctx.registry, "artifacts", None),
        workspace_id=ctx.workspace_id,
        conversation_id=ctx.conversation_id,
        turn_id=ctx.turn_id,
        capture_truncated=result.truncated,
        raw_total_bytes=raw_total_bytes,
        token_budget=token_budget,
    )
    metadata = {
        "output_family": optimized.family,
        "raw_bytes": optimized.raw_bytes,
        "optimized_bytes": optimized.output_bytes,
        "omitted_lines": optimized.omitted_lines,
        "raw_artifact_id": optimized.raw_artifact_id,
        "capture_truncated": optimized.capture_truncated,
        "raw_total_bytes": optimized.raw_total_bytes,
        "raw_estimated_tokens": optimized.raw_estimated_tokens,
        "output_estimated_tokens": optimized.output_estimated_tokens,
        "tokens_saved": optimized.tokens_saved,
        "token_budget": token_budget,
        "raw_capture_available": optimized.raw_capture_available,
        "full_raw_recoverable": optimized.full_raw_recoverable,
        "artifact_error": optimized.artifact_error,
    }
    if diagnostics:
        metadata["compiler_diagnostics"] = diagnostics
    return optimized.output, metadata, optimized.changed


class PythonComputeHandler:
    def execute(self, args: Dict[str, Any], ctx: ToolContext):
        from kitt.tools.models import ToolResult

        execution = ctx.registry.safe_python.execute(
            code=args.get("code", ""),
            inputs=args.get("inputs", {}),
            result_var=args.get("result_var", "_result"),
        )
        return ToolResult(
            success=execution.success,
            output=execution.output,
            error=execution.error,
            bytes_count=len(execution.output.encode("utf-8")),
            truncated=execution.truncated,
        )


class ApplyPatchHandler:
    def execute(self, args: Dict[str, Any], ctx: ToolContext):
        from kitt.tools.models import ToolResult

        patch_text = args.get("patch", "")
        blocks = ctx.registry.parser.parse(patch_text)
        if not blocks:
            return ToolResult(False, "", "No valid SEARCH/REPLACE or unified-diff blocks found.")

        try:
            resolved_paths = {
                block.file_path: _scoped_relative_path(ctx, block.file_path)
                for block in blocks
            }
        except PermissionError as exc:
            return ToolResult(False, "", str(exc))

        integrity = args.get(PATCH_INTEGRITY_KEY)
        if integrity is not None:
            if not isinstance(integrity, dict):
                return ToolResult(False, "", "Invalid patch integrity manifest.")
            import hashlib

            for requested_path, relative in resolved_paths.items():
                if relative not in integrity:
                    return ToolResult(
                        False, "", f"Missing integrity record for {relative}."
                    )
                expected = integrity[relative]
                target = ctx.registry.root_path / relative
                if expected is None:
                    if target.exists():
                        return ToolResult(
                            False,
                            "",
                            f"File {relative} appeared after approval request.",
                        )
                    continue
                if not target.is_file():
                    return ToolResult(
                        False,
                        "",
                        f"File {relative} disappeared after approval request.",
                    )
                actual = hashlib.sha256(target.read_bytes()).hexdigest()
                if actual != expected:
                    return ToolResult(
                        False,
                        "",
                        f"File {relative} changed after approval request.",
                    )

        coordinator = getattr(ctx.registry, "coordinator", None)
        security = ctx.security_context
        if (
            coordinator is not None
            and security is not None
            and getattr(security, "principal_type", "") == "CHILD"
        ):
            try:
                coordinator.claim_paths(
                    resolved_paths.values(), security.principal_id, f"patch turn {ctx.turn_id}"
                )
            except Exception as exc:
                return ToolResult(False, "", f"Coordination conflict: {exc}")

        edit_result = ctx.registry.applier.apply(
            blocks,
            root_dir=str(ctx.registry.root_path),
            allow_overwrite_existing=True,
            workspace_id=ctx.workspace_id,
            conversation_id=ctx.conversation_id,
            turn_id=ctx.turn_id,
        )
        if edit_result.success:
            changed = edit_result.applied_files + edit_result.created_files
            ctx.registry._refresh_index(changed)
            return ToolResult(
                success=True,
                output=f"Applied edit to {len(changed)} file(s).",
                metadata={"edit_result": edit_result},
            )
        return ToolResult(
            success=False,
            output="",
            error="\n".join(edit_result.errors),
            metadata={"edit_result": edit_result},
        )


class RunCommandHandler:
    _ALLOWED_ARGS = frozenset(
        {"argv", "cwd", "timeout_seconds", "max_tokens", "token_budget", "network"}
    )

    def execute(self, args: Dict[str, Any], ctx: ToolContext):
        from kitt.tools.models import ToolResult

        if ctx.security_context is not None and ctx.security_context.is_path_scoped:
            return ToolResult(
                False,
                "",
                "run_command is denied for path-scoped principals because subprocess filesystem access cannot be safely confined.",
            )

        unsupported = sorted(set(args) - self._ALLOWED_ARGS - {"shell_session"})
        if unsupported:
            return ToolResult(
                False,
                "",
                "process.run accepts only argv, cwd, timeout_seconds, network, max_tokens, and token_budget; "
                f"unsupported argument(s): {', '.join(unsupported)}",
            )

        raw_argv = args.get("argv")
        if (
            not isinstance(raw_argv, list)
            or not raw_argv
            or not isinstance(raw_argv[0], str) or not raw_argv[0]
            or not all(isinstance(item, str) and "\x00" not in item for item in raw_argv)
        ):
            return ToolResult(
                False,
                "",
                "process.run requires a non-empty executable and string arguments without NUL bytes.",
            )
        argv = list(raw_argv)
        shell_session = args.get("shell_session", False)
        if type(shell_session) is not bool or (shell_session and (len(argv) != 3 or argv[:2] != ["sh", "-c"])):
            return ToolResult(False, "", "shell_session requires argv ['sh', '-c', script].")

        cwd = args.get("cwd")
        if cwd is not None and not isinstance(cwd, str):
            return ToolResult(False, "", "process.run cwd must be a workspace-relative string.")

        network_requested = args.get("network", False)
        if not isinstance(network_requested, bool):
            return ToolResult(False, "", "process.run network must be a boolean when provided.")

        try:
            timeout_seconds = int(args.get("timeout_seconds", PROCESS_DEFAULT_TIMEOUT_SECONDS) or PROCESS_DEFAULT_TIMEOUT_SECONDS)
        except (TypeError, ValueError):
            return ToolResult(False, "", "process.run timeout_seconds must be an integer.")
        timeout_seconds = max(PROCESS_MIN_TIMEOUT_SECONDS, min(timeout_seconds, PROCESS_MAX_TIMEOUT_SECONDS))

        from kitt.domain.toolchain_recovery import NPM_BOOTSTRAP_STEP, manual_cache_mutation
        from kitt.runtime.toolchain_recovery import (
            attach_literal_gate_receipt, blocked, candidate, context_for_tool, effective_args, offer,
        )

        if ctx.origin == "MODEL" and manual_cache_mutation(argv):
            return ToolResult(
                False, "", "Do not copy, rename or fabricate dependency cache artifacts; provision using "
                "the package manager with approval.",
                metadata={"failure_kind": "DEPENDENCY_CACHE_MUTATION_DENIED", "retry_same_command": False},
            )

        recovery = context_for_tool(ctx)
        gate = candidate(recovery, args, ctx.security_context) if recovery is not None else None
        if gate is not None:
            if cached := blocked(recovery, gate, "run_command"):
                return ToolResult(False, "", cached.error, metadata=cached.metadata)
            if ctx.approval_grant is None:
                effective = effective_args(args, gate)
                argv, cwd, shell_session = effective["argv"], effective["cwd"], False

        try:
            sandbox_profile = (
                "workspace-write+network"
                if network_requested
                else "workspace-write"
            )
            from kitt.domain.shell_facade import is_validation_process, shell_command_script, validation_status_is_ambiguous
            validation_toolchain = (
                not shell_session and shell_command_script(argv) is None
                and (
                    is_validation_process(argv)
                    or (
                        argv[0].rsplit("/", 1)[-1] in {"gradle", "gradlew"}
                        and argv[1:] in (["--offline", "classes"], ["--offline", "check"])
                    )
                    or (argv[0] == "npm" and argv[1:] in (["run", "-s", "build"], ["run", "-s", "test"]))
                )
                and not validation_status_is_ambiguous(argv)
            )
            runner = ctx.registry.process_runner.run
            if shell_session:
                manager = getattr(ctx.registry, "process_manager", None)
                if manager is None or ctx.security_context is None:
                    raise PermissionError("persistent shell requires a managed process and security context")
                runner = lambda argv, **options: manager.run_shell(
                    argv, conversation_id=ctx.conversation_id, turn_id=ctx.turn_id,
                    security_context=ctx.security_context, **options)
            result = runner(
                argv,
                timeout_seconds=timeout_seconds,
                cwd=cwd,
                sandbox_profile=sandbox_profile,
                # A command approval (including network approval) is not
                # authorization to expose the host filesystem.
                require_strong_sandbox=True,
                **({"prefer_docker_toolchain": True, "preinstalled_toolchain_only": not network_requested}
                   if validation_toolchain or (gate is not None and gate.step == NPM_BOOTSTRAP_STEP) else {}),
                **({"cancellation": ctx.registry.cancellation_registry.token(ctx.turn_id)}
                   if getattr(ctx.registry, "cancellation_registry", None) is not None and ctx.turn_id else {}),
            )
        except FileNotFoundError:
            return ToolResult(False, "", f"Executable or cwd not found for process.run: {argv[0]}")
        except SandboxUnavailable as exc:
            return ToolResult(
                False, "",
                f"Command sandbox unavailable: {exc}. Host execution requires a "
                "functional OS sandbox; check bubblewrap version and user-namespace support "
                "on the host, or run authorized commands through an authenticated isolated VM. "
                "Do not retry this host command until the sandbox environment changes.",
            )
        except (NotADirectoryError, PermissionError, OSError, ValueError) as exc:
            return ToolResult(False, "", f"Command execution failed: {exc}")
        notify = getattr(ctx.registry, "note_process_workspace_change", None)
        if notify is not None:
            notify(argv)
        default_budget = 3000 if (len(argv) == 3 and argv[0] == "sh" and argv[1] == "-c") else 1200
        output, metadata, compacted = _optimized_process_output(
            ctx, argv, result, _token_budget(args, default_budget)
        )
        metadata = {
            **metadata,
            "returncode": result.returncode,
            "timed_out": result.timed_out,
            "cancelled": result.cancelled,
            "sandbox": {
                "profile": result.sandbox_profile,
                "backend": result.sandbox_backend,
                "strong": result.sandbox_strong,
                "network_isolated": result.sandbox_network_isolated,
            },
        }
        if result.timed_out:
            command_error = "Command timed out"
        elif result.cancelled:
            command_error = "Command cancelled"
        elif result.returncode == 126:
            command_error = (
                "Command exited with code 126: executable was found but could not be "
                "invoked. Check execute permissions, script interpreter/shebang, and "
                "sandbox-visible runtime dependencies."
            )
        elif result.returncode != 0:
            command_error = f"Command exited with code {result.returncode}"
        else:
            command_error = None
        if not command_error and is_validation_process(argv) and validation_status_is_ambiguous(argv):
            command_error = "Validation exit status is unconfirmed; execute the validator alone."
            metadata.update(failure_kind="VALIDATION_STATUS_UNCONFIRMED", retry_same_command=False)
        if not result.timed_out and not result.cancelled and command_error:
            from kitt.domain.toolchain_recovery import classify_toolchain_failure

            blocker = classify_toolchain_failure(
                argv, f"{result.stderr or ''}\n{result.stdout or ''}",
                network_isolated=result.sandbox_network_isolated, returncode=result.returncode,
            )
            if blocker:
                kind, hint = blocker
                metadata.update(failure_kind=kind, remediation_hint=hint, retry_same_command=False)
                command_error += ". " + hint
        if gate is not None and not command_error and ctx.approval_grant is None:
            command_error = attach_literal_gate_receipt(gate, argv, metadata)
        if gate is not None and command_error:
            from kitt.runtime.models import SafeRuntimeResult

            proposed = offer(recovery, gate, SafeRuntimeResult(
                False, "run_command", data={"stdout": result.stdout, "stderr": result.stderr},
                error=command_error, metadata=metadata,
            ), ctx.turn_id)
            if proposed.requires_approval:
                return ToolResult(False, "", proposed.error, requires_approval=True, metadata={
                    "operation": proposed.operation, "approval_action": proposed.approval_action,
                    "approval_payload": proposed.approval_payload, "required_capability": proposed.required_capability,
                    **proposed.metadata,
                })
        return ToolResult(
            success=(
                command_error is None
            ),
            output=output,
            error=command_error,
            bytes_count=len(output.encode()),
            truncated=result.truncated or compacted,
            metadata=metadata,
        )


def _git_pathspec_args(ctx: ToolContext) -> list[str]:
    security = ctx.security_context
    if security is None or security.path_scope is None:
        return []
    return ["--", *sorted(security.path_scope)]


def _workspace_git_result(ctx: ToolContext, argv: list[str]):
    # Disable delegated diff drivers and workspace fsmonitor hooks. Both
    # Git actions are still confined by the worker, never by argv alone.
    return ctx.registry.process_runner.run(
        ["git", "-c", "core.fsmonitor=false", *argv[1:]],
        timeout_seconds=30,
        sandbox_profile="workspace-write",
        require_strong_sandbox=True,
    )


class GitStatusHandler:
    def execute(self, args: Dict[str, Any], ctx: ToolContext):
        from kitt.tools.models import ToolResult

        argv = ["git", "status", "--short", *_git_pathspec_args(ctx)]
        try:
            result = _workspace_git_result(ctx, argv)
        except SandboxUnavailable as exc:
            return ToolResult(False, "", f"Command sandbox unavailable: {exc}")
        output, metadata, compacted = _optimized_process_output(
            ctx, argv, result, _token_budget(args, 600)
        )
        return ToolResult(
            success=result.returncode == 0,
            output=output,
            error=(result.stderr or None) if result.returncode != 0 else None,
            bytes_count=len(output.encode("utf-8")),
            truncated=result.truncated or compacted,
            metadata=metadata,
        )


class GitDiffHandler:
    def execute(self, args: Dict[str, Any], ctx: ToolContext):
        from kitt.tools.models import ToolResult

        argv = ["git", "diff", "--no-ext-diff", "--no-textconv", *_git_pathspec_args(ctx)]
        try:
            result = _workspace_git_result(ctx, argv)
        except SandboxUnavailable as exc:
            return ToolResult(False, "", f"Command sandbox unavailable: {exc}")
        output, metadata, compacted = _optimized_process_output(
            ctx, argv, result, _token_budget(args, 1200)
        )
        return ToolResult(
            success=result.returncode == 0,
            output=output,
            error=(result.stderr or None) if result.returncode != 0 else None,
            bytes_count=len(output.encode("utf-8")),
            truncated=result.truncated or compacted,
            metadata=metadata,
        )
