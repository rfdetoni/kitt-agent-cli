from __future__ import annotations

import hashlib
import ast
import json
import logging
import math
from typing import Any, Dict, Optional

from kitt_protocol import MAX_TOOL_ARGUMENT_BYTES, decode_json_object

from kitt.domain.tokens import TokenCounter
from kitt.runtime.progressive import compact_model_result
from kitt.tools.handlers import ToolContext, ToolHandler
from kitt.tools.handlers.system import PATCH_INTEGRITY_KEY

logger = logging.getLogger(__name__)


def _decode_operation_arguments(raw: str) -> dict:
    """Accept JSON or a bounded Python literal containing JSON-compatible values."""
    if len(raw.encode("utf-8")) > MAX_TOOL_ARGUMENT_BYTES:
        raise ValueError("operation arguments too large")
    try:
        return decode_json_object(raw)
    except ValueError:
        tree = ast.parse(raw, mode="eval")
        nodes = [(tree.body, 0)]
        count = 0
        while nodes:
            node, depth = nodes.pop()
            count += 1
            if count > 10000 or depth > 32:
                raise ValueError("operation arguments too complex") from None
            if isinstance(node, ast.Dict):
                keys = [key.value if isinstance(key, ast.Constant) else None for key in node.keys]
                if any(not isinstance(key, str) for key in keys) or len(set(keys)) != len(keys):
                    raise ValueError("object keys must be unique strings") from None
                nodes.extend((value, depth + 1) for value in node.values)
            elif isinstance(node, ast.List):
                nodes.extend((item, depth + 1) for item in node.elts)
            elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
                nodes.append((node.operand, depth + 1))
            elif isinstance(node, ast.Constant):
                if type(node.value) not in (str, int, float, bool, type(None)):
                    raise ValueError("invalid literal") from None
                if isinstance(node.value, float) and not math.isfinite(node.value):
                    raise ValueError("non-finite number") from None
            else:
                raise ValueError("invalid literal") from None
        result = ast.literal_eval(tree)
        if not isinstance(result, dict):
            raise ValueError("operation arguments must be an object") from None
        return result


class SafeRuntimeHandler(ToolHandler):
    """Single compact model-facing entry point for SafeRuntime operations."""

    @staticmethod
    def _patch_integrity_metadata(
        ctx: ToolContext, payload: dict
    ) -> tuple[list[str], dict[str, str | None]]:
        patch_text = str(payload.get("patch", ""))
        blocks = ctx.registry.parser.parse(patch_text)
        affected: list[str] = []
        before_hashes: dict[str, Optional[str]] = {}
        integrity_manifest: dict[str, str | None] = {}
        for block in blocks:
            is_safe, target, error = ctx.registry.path_policy.validate_path(block.file_path)
            if not is_safe or not target:
                raise PermissionError(error or "Patch path is outside workspace")
            relative = target.relative_to(ctx.registry.root_path).as_posix()
            if ctx.security_context is not None:
                ctx.security_context.assert_path_allowed(relative)
            affected.append(relative)
            if target.exists() and target.is_file():
                digest = hashlib.sha256(target.read_bytes()).hexdigest()
                before_hashes[relative] = digest
                integrity_manifest[relative] = digest
            else:
                before_hashes[relative] = None
                integrity_manifest[relative] = None
        payload[PATCH_INTEGRITY_KEY] = integrity_manifest
        return affected, before_hashes

    def execute(self, args: Dict[str, Any], ctx: ToolContext) -> Any:
        from kitt.tools.models import ToolResult

        operation = str(args.get("operation", "")).strip()
        operation_args = args.get("arguments", {})
        if not operation:
            return ToolResult(False, "", "Argument 'operation' is required for kitt_runtime")
        if isinstance(operation_args, str):
            try:
                operation_args = _decode_operation_arguments(operation_args)
            except (ValueError, TypeError, SyntaxError, UnicodeError, RecursionError, MemoryError):
                pass
        if not isinstance(operation_args, dict):
            return ToolResult(False, "", "Argument 'arguments' must be an object (for example, {\"path\":\"file.txt\"})")

        security_context = ctx.security_context
        if security_context is None:
            return ToolResult(
                False,
                "",
                "ExecutionSecurityContext is required for kitt_runtime (fail-closed).",
            )
        try:
            security_context.assert_scope(ctx.workspace_id, ctx.conversation_id)
        except PermissionError as exc:
            return ToolResult(False, "", str(exc))

        safe_runtime = getattr(ctx.registry, "_safe_runtime_instance", None)
        if (
            safe_runtime is None
            or safe_runtime.conversation_id != ctx.conversation_id
            or safe_runtime.workspace_id != ctx.workspace_id
        ):
            # Tool registration only needs this broker; load the facade and
            # its executors after admitting the first scoped runtime call.
            from kitt.runtime.safe_runtime import SafeRuntime

            safe_runtime = SafeRuntime(
                workspace_root=ctx.registry.root_path,
                workspace_id=ctx.workspace_id,
                conversation_id=ctx.conversation_id,
                tool_registry=ctx.registry,
                repository_index=ctx.registry.repository_index,
                artifact_store=ctx.registry.artifacts,
                child_manager=ctx.registry.child_manager,
                goal_service=ctx.registry.goal_service,
                memory_service=getattr(ctx.registry, "memory_service", None),
                skill_manager=getattr(ctx.registry, "skill_manager", None),
                surface_service=getattr(ctx.registry, "surface_service", None),
                backend_service=getattr(ctx.registry, "backend_service", None),
                process_manager=getattr(ctx.registry, "process_manager", None),
                wake_scheduler=getattr(ctx.registry, "wake_scheduler", None),
                harness_refiner=getattr(ctx.registry, "harness_refiner", None),
                db=getattr(ctx.registry, "db", None),
            )
            ctx.registry._safe_runtime_instance = safe_runtime

        result = safe_runtime.execute(
            operation=operation,
            arguments=operation_args,
            turn_id=ctx.turn_id,
            origin=ctx.origin,
            security_context=security_context,
            approval_grant=ctx.approval_grant,
            expected_approval_id=ctx.expected_approval_id,
        )
        logger.debug(
            "runtime operation=%s success=%s approval=%s error=%r",
            operation,
            result.success,
            result.requires_approval,
            result.error,
        )

        event_bus = getattr(ctx.registry, "event_bus", None)
        if event_bus is not None:
            event_bus.publish(
                "RuntimeOperation",
                {
                    "operation": operation,
                    "success": result.success,
                    "requires_approval": result.requires_approval,
                    "duration_ms": result.duration_ms,
                    "trace_id": security_context.trace_id,
                    "principal_type": security_context.principal_type,
                    "principal_id": security_context.principal_id,
                },
            )

        if result.requires_approval:
            approval_payload = result.approval_payload or dict(operation_args)
            affected_paths: list[str] = []
            before_hashes: dict[str, Optional[str]] = {}
            if operation == "repo.edit_symbol":
                path = approval_payload.get("path")
                if isinstance(path, str) and path:
                    affected_paths = [path]
                    before_hashes = {path: approval_payload.get("expected_file_hash")}
            if result.resume_tool_name == "apply_patch":
                try:
                    affected_paths, before_hashes = self._patch_integrity_metadata(
                        ctx, approval_payload
                    )
                except PermissionError as exc:
                    return ToolResult(False, "", str(exc))

            return ToolResult(
                success=False,
                output="",
                error=result.error,
                requires_approval=True,
                metadata={
                    "operation": result.operation,
                    "requires_approval": True,
                    "approval_action": result.approval_action,
                    "approval_payload": approval_payload,
                    "required_capability": result.required_capability,
                    "resume_tool_name": result.resume_tool_name,
                    "affected_paths": affected_paths,
                    "before_hashes": before_hashes,
                    "duration_ms": result.duration_ms,
                },
            )

        metadata = {
            "operation": result.operation,
            "context_handles": result.context_handles,
            "tokens_saved": result.tokens_saved,
            "duration_ms": result.duration_ms,
            **(result.metadata or {}),
        }
        if result.success and operation == "repo.edit_symbol" and isinstance(result.data, dict):
            changed_path = str(result.data.get("path") or "").strip()
            if changed_path and result.data.get("changed"):
                metadata["changed_paths"] = [changed_path]
        if result.success and operation.startswith("surface.") and isinstance(result.data, dict):
            if operation in {"surface.publish", "surface.patch", "surface.get"}:
                metadata["surface"] = result.data
            elif operation == "surface.action":
                metadata["surface_action"] = result.data
            elif operation == "surface.delete":
                metadata["surface_delete"] = result.data

        edit_result = metadata.get("edit_result")
        if result.success and edit_result is not None:
            ctx.registry.record_edit_result(
                conversation_id=ctx.conversation_id,
                turn_id=ctx.turn_id,
                edit_result=edit_result,
                kind="kitt_runtime",
            )

        projected = None
        if result.success and operation in {"repo.search", "repo.list"}:
            search_view = str(operation_args.get("view", "files") or "files").strip().lower()
            if operation == "repo.list" or search_view in {"matches", "detail", "detailed"}:
                projected = compact_model_result(
                    result.data,
                    operation,
                    artifact_store=ctx.registry.artifacts,
                    workspace_id=ctx.workspace_id,
                    conversation_id=ctx.conversation_id,
                    turn_id=ctx.turn_id,
                )
        if projected is not None:
            output, projection_metadata = projected
            metadata.update(projection_metadata)
        else:
            output = (
                json.dumps(
                    result.data,
                    ensure_ascii=False,
                    separators=(",", ":") if metadata.get("aci_progressive") else None,
                )
                if isinstance(result.data, (dict, list))
                else str(result.data or "")
            )
            if result.success and operation in {"repo.search", "repo.list"}:
                output_tokens = TokenCounter.count_tokens(output)
                if not metadata.get("aci_progressive"):
                    metadata.update({
                        "raw_estimated_tokens": output_tokens,
                        "output_estimated_tokens": output_tokens,
                        "tokens_saved": 0,
                    })
        return ToolResult(
            success=result.success,
            output=output,
            error=result.error,
            metadata=metadata,
        )
