from __future__ import annotations

from typing import Any
from copy import deepcopy

from kitt_protocol import AGENT_CONTRACT_VERSION, AGENT_WIRE_FORMAT

from kitt.integrations.semantic import SemanticCodeIntelligence
from kitt.runtime import core_runtime as _core
from kitt.runtime.search_fallback import full_scan_search
from kitt.runtime.read_batch import execute_read_batch, POSITIONAL_DIGEST
from kitt.runtime.argument_contracts import (
    LEAN_ARGUMENT_CONTRACTS,
    LIST_DEFAULT_LIMIT,
    LIST_MAX_DEPTH,
    LIST_MAX_ENTRIES,
    SEARCH_DEFAULT_MAX_PER_FILE,
    SEARCH_DEFAULT_MAX_RESULTS,
    SEARCH_MAX_PER_FILE,
    SEARCH_MAX_RESULTS,
)
from kitt.runtime.revision_refs import execute_revision_ref
from kitt.security.workspace_fs import WorkspaceFileSystem
from kitt.security.workspace_mutations import delete_path, list_entries, move_path

from kitt.runtime.models import RuntimeOperationSpec, SafeRuntimeResult
from kitt.runtime.operations import OPERATION_REGISTRY, OPERATION_SPECS


# Policy aliases describe authority, not argument compatibility.
_SCHEMA_DELEGATES = frozenset({
    "repo.read", "repo.search", "repo.write_file", "repo.create_directory",
    "patch.apply", "process.run", "artifacts.store", "artifacts.read",
    "children.spawn", "sandbox.python",
})


class SafeRuntime(_core.SafeRuntime):
    """SafeRuntime facade adding optional semantic/security and filesystem adapters."""

    operation_registry = OPERATION_REGISTRY

    @property
    def semantic(self) -> SemanticCodeIntelligence:
        engine = getattr(self, "_semantic_code_intelligence", None)
        if engine is None:
            engine = SemanticCodeIntelligence(self.root)
            self._semantic_code_intelligence = engine
        return engine

    @staticmethod
    def _bounded_paths(args: dict[str, Any]) -> list[str]:
        raw = args.get("paths")
        if raw is None:
            path = str(args.get("path") or "").strip()
            return [path] if path else []
        if not isinstance(raw, (list, tuple)):
            raise ValueError("'paths' must be an array")
        return [str(path) for path in raw[:64] if str(path).strip()]

    @staticmethod
    def _assert_path_scope(security_context, paths: list[str]) -> None:
        if security_context is not None:
            for path in paths:
                security_context.assert_path_allowed(path)

    def _semantic_dispatch(self, op: str, args: dict[str, Any], security_context):
        path = str(args.get("path") or "").strip()
        line = max(1, int(args.get("line", 1) or 1))
        column = max(0, int(args.get("column", 0) or 0))
        positional = {"repo.definition", "repo.hover", "repo.references_semantic", "repo.diagnostics", "repo.call_hierarchy", "repo.outline"}
        if op in positional:
            if not path:
                raise ValueError(f"'{op}' requires path")
            self._assert_path_scope(security_context, [path])

        if op == "repo.definition":
            data = self.semantic.definition(path, line, column)
        elif op == "repo.hover":
            data = self.semantic.hover(path, line, column)
        elif op == "repo.references_semantic":
            data = self.semantic.references(path, line, column, limit=max(1, min(int(args.get("limit", 100)), 1000)))
        elif op == "repo.diagnostics":
            data = self.semantic.diagnostics(path)
        elif op == "repo.call_hierarchy":
            data = self.semantic.call_hierarchy(path, line, column)
        elif op == "repo.outline":
            data = self.semantic.outline(path)
        elif op == "repo.ast_search":
            pattern = str(args.get("pattern") or "")
            paths = self._bounded_paths(args) or ["."]
            self._assert_path_scope(security_context, paths)
            raw_globs = args.get("globs") or []
            if not isinstance(raw_globs, (list, tuple)):
                raise ValueError("'globs' must be an array")
            data = self.semantic.ast_search(
                pattern,
                paths=paths,
                language=(str(args.get("language")).strip() if args.get("language") else None),
                globs=[str(item) for item in raw_globs[:32]],
                limit=max(1, min(int(args.get("limit", 100)), 1000)),
                timeout_seconds=max(1.0, min(float(args.get("timeout_seconds", 15)), 120.0)),
            )
        elif op == "security.scan":
            paths = self._bounded_paths(args)
            if not paths:
                raise ValueError("'security.scan' requires one or more changed paths")
            self._assert_path_scope(security_context, paths)
            data = self.semantic.security_scan(
                paths,
                config_path=(str(args.get("config_path")).strip() if args.get("config_path") else None),
                max_findings=max(1, min(int(args.get("max_findings", 200)), 5000)),
                timeout_seconds=max(1.0, min(float(args.get("timeout_seconds", 30)), 600.0)),
            )
        else:
            raise ValueError(f"Unsupported semantic operation: {op}")
        return SafeRuntimeResult(True, op, data=data)

    def _op_repo_search(self, args, turn_id, origin, security_context):
        result = super()._op_repo_search(args, turn_id, origin, security_context)
        if not result.success or str((result.metadata or {}).get("method", "")) != "scanner":
            return result
        allowed = (
            (lambda path: security_context.allows_path(path))
            if security_context is not None
            else None
        )
        scan_args = dict(args)
        scan_args.update({
            "query": scan_args.get("query", scan_args.get("pattern", "")),
            "max_results": _core._runtime_int(
                scan_args.get("max_results", scan_args.get("limit", SEARCH_DEFAULT_MAX_RESULTS)),
                SEARCH_DEFAULT_MAX_RESULTS, 1, SEARCH_MAX_RESULTS,
            ),
            "max_per_file": _core._runtime_int(
                scan_args.get("max_per_file", SEARCH_DEFAULT_MAX_PER_FILE),
                SEARCH_DEFAULT_MAX_PER_FILE, 1, SEARCH_MAX_PER_FILE,
            ),
        })
        data = full_scan_search(self.root, scan_args, path_allowed=allowed)
        return SafeRuntimeResult(
            True,
            "repo.search",
            data=data,
            tokens_saved=max(0, int(data.get("omitted_matches", 0)) * 8),
            metadata={
                "backend": "scanner",
                "method": "scanner_full",
                "complete_file_scan": True,
                "max_tokens": int(args.get("max_tokens", args.get("token_budget", 1200)) or 1200),
            },
        )

    @staticmethod
    def _is_diagnostic_log(path: str) -> bool:
        name = path.rsplit("/", 1)[-1].lower()
        return (
            name.endswith(".log")
            and (
                name.startswith("kitt-agent")
                or name.startswith("kitt-reverse-proxy")
            )
        )

    def _op_repo_list(self, args: dict[str, Any], security_context):
        rel = str(args.get("path") or ".")
        limit = max(1, min(int(args.get("limit", LIST_DEFAULT_LIMIT) or LIST_DEFAULT_LIMIT), LIST_MAX_ENTRIES))
        recursive = bool(args.get("recursive", False))
        raw_depth = args.get("depth", args.get("max_depth"))
        if raw_depth is None:
            depth = LIST_MAX_DEPTH if recursive else 1
        else:
            depth = max(1, min(int(raw_depth or 1), LIST_MAX_DEPTH))
            if args.get("recursive") is False:
                depth = 1
        fs = WorkspaceFileSystem(self.root)
        relative = fs.relative(rel)
        if security_context is not None:
            if not security_context.allows_path(relative) and not security_context.is_ancestor_of_allowed_path(relative):
                raise PermissionError(f"Path '{relative}' is outside the principal path scope")

        from collections import deque

        entries: list[dict[str, Any]] = []
        queue: deque[tuple[str, int]] = deque([(relative, 1)])
        truncated = False

        while queue and len(entries) < limit:
            current, level = queue.popleft()
            remaining = limit - len(entries)
            children = list_entries(fs, current, limit=min(500, remaining + 1))
            if len(children) > remaining:
                truncated = True
                children = children[:remaining]

            for entry in children:
                path = str(entry["path"])
                if self._is_diagnostic_log(path):
                    continue
                if security_context is not None and security_context.is_path_scoped:
                    if not (
                        security_context.allows_path(path)
                        or security_context.is_ancestor_of_allowed_path(path)
                    ):
                        continue
                entries.append(entry)
                if (
                    entry.get("type") == "directory"
                    and level < depth
                    and len(entries) < limit
                ):
                    queue.append((path, level + 1))
                if len(entries) >= limit:
                    truncated = truncated or bool(queue)
                    break

        if queue:
            truncated = True

        return SafeRuntimeResult(
            True,
            "repo.list",
            data={
                "entries": entries,
                "truncated": truncated,
                "path": relative,
                "depth": depth,
                "recursive": depth > 1,
            },
            metadata={"method": "workspace_fs", "output_family": "listing"},
        )

    def _op_repo_move(self, op: str, args: dict[str, Any], turn_id: str, security_context):
        source = str(args.get("source") or args.get("path") or "").strip()
        destination = str(args.get("destination") or args.get("target") or "").strip()
        if not source or not destination:
            raise ValueError(f"'{op}' requires source and destination")
        self._assert_path_scope(security_context, [source, destination])
        coordinator = getattr(self.registry, "coordinator", None) if self.registry else None
        if (
            coordinator is not None
            and security_context is not None
            and str(getattr(security_context, "principal_type", "")).upper() == "CHILD"
        ):
            coordinator.claim_paths(
                [source, destination],
                str(security_context.principal_id),
                f"{op} mutation",
                wait_timeout=8.0,
            )
        fs = WorkspaceFileSystem(self.root)
        data = move_path(
            fs,
            source,
            destination,
            overwrite=bool(args.get("overwrite", False)),
            expected_sha256=(str(args.get("expected_content_hash")).strip() if args.get("expected_content_hash") else None),
            create_parents=bool(args.get("create_parents", True)),
        )
        source_rel = str(data["source"])
        destination_rel = str(data["destination"])
        if self.registry is not None:
            self.registry._refresh_index([source_rel, destination_rel])
            self.registry.record_changed_paths(
                conversation_id=self.conversation_id,
                turn_id=turn_id,
                changed=[source_rel, destination_rel],
                kind=op,
            )
        self.retrieval_guard.invalidate()
        return SafeRuntimeResult(True, op, data=data, metadata={"changed_paths": [source_rel, destination_rel]})

    def _op_repo_delete(self, args: dict[str, Any], turn_id: str, security_context):
        path = str(args.get("path") or "").strip()
        if not path:
            raise ValueError("'repo.delete' requires path")
        self._assert_path_scope(security_context, [path])
        coordinator = getattr(self.registry, "coordinator", None) if self.registry else None
        if (
            coordinator is not None
            and security_context is not None
            and str(getattr(security_context, "principal_type", "")).upper() == "CHILD"
        ):
            coordinator.claim_paths(
                [path],
                str(security_context.principal_id),
                "repo.delete mutation",
                wait_timeout=8.0,
            )
        fs = WorkspaceFileSystem(self.root)
        data = delete_path(
            fs,
            path,
            recursive=bool(args.get("recursive", False)),
            expected_sha256=(str(args.get("expected_content_hash")).strip() if args.get("expected_content_hash") else None),
        )
        changed = [str(data["path"])]
        if self.registry is not None:
            self.registry._refresh_index(changed)
            self.registry.record_changed_paths(
                conversation_id=self.conversation_id,
                turn_id=turn_id,
                changed=changed,
                kind="repo.delete",
            )
        self.retrieval_guard.invalidate()
        return SafeRuntimeResult(True, "repo.delete", data=data, metadata={"changed_paths": changed})

    def _dispatch(
        self,
        op,
        args,
        turn_id,
        origin,
        security_context,
        capabilities,
        grant,
        expected_approval_id,
        automatic_budget_reserved: bool = False,
    ):
        if op == "runtime.capabilities":
            requested = args.get("operations", [])
            if (set(args) - {"operations"} or not isinstance(requested, list)
                or len(requested) > 8 or any(not isinstance(name, str) or name not in OPERATION_SPECS for name in requested)):
                return SafeRuntimeResult(False, op, error="runtime.capabilities accepts operations: up to 8 registered names")
            disclosed = []
            for name in requested:
                spec = OPERATION_SPECS[name]
                tool = spec.policy_tool_action
                definitions = (
                    self.registry.get_tool_definitions([tool])
                    if self.registry is not None and tool and name in _SCHEMA_DELEGATES
                    else []
                )
                if name in LEAN_ARGUMENT_CONTRACTS:
                    arguments = deepcopy(LEAN_ARGUMENT_CONTRACTS[name])
                    schema_source = "runtime"
                else:
                    arguments = definitions[0].get("args") if definitions else None
                    schema_source = tool if arguments is not None else None
                disclosed.append({"operation": name, "required_capability": spec.required_capability,
                    "arguments": arguments,
                    "schema_source": schema_source,
                    "schema_status": "runtime" if name in LEAN_ARGUMENT_CONTRACTS else "delegate" if arguments is not None else "unavailable",
                    "capability_permitted": spec.required_capability is None or spec.required_capability in capabilities})
            sandbox = getattr(getattr(self.registry, "process_runner", None), "sandbox", None)
            strong_sandbox = bool(
                sandbox is not None and sandbox.is_strong_available("workspace-write")
            )
            return SafeRuntimeResult(True, op, data={
                "workspace_process_sandbox": {
                    "available": strong_sandbox,
                    "required": "functional bubblewrap>=0.12 or local Docker with prepared image",
                    "diagnostic": (
                        sandbox.bubblewrap_diagnostic()
                        if sandbox is not None and hasattr(sandbox, "bubblewrap_diagnostic")
                        else "sandbox not attached"
                    ),
                    "fallback": "Docker scoped worker when bubblewrap is unavailable; never unsandboxed process.run",
                },
                "format": AGENT_WIRE_FORMAT,
                "host_tool": "kitt_runtime",
                "operations": sorted(OPERATION_SPECS),
                "disclosed": disclosed,
                "authorization": "Capability presence is informational; every execution still requires host policy, path scope and any approval or sandbox checks.",
                "features": ["repo.batch_read", "repo.ref.create", "repo.ref.read",
                             "repo.ref.write", "plan.patch", "plan.inspect", "sandbox.python",
                             "sandbox.run", "test.run", "git.action", "mcp.discover", "mcp.describe",
                             "recipe.list", "recipe.inspect", "recipe.run",
                             "recipe.preview", "recipe.apply", "recipe.rewind",
                             "review.preview", "review.diff", "review.apply", "review.rewind",
                             "browser.diagnose"],
                "positional_schema_digest": POSITIONAL_DIGEST,
                "frame_batch": False,
                "early_stream_termination": False,
                "agent_contract_version": AGENT_CONTRACT_VERSION,
            })
        if op in {"repo.ref.create", "repo.ref.read", "repo.ref.write"}:
            return execute_revision_ref(self, op, args, security_context=security_context)
        if op == "repo.batch_read":
            return execute_read_batch(
                self, args, turn_id=turn_id, origin=origin,
                capabilities=capabilities, security_context=security_context,
            )
        if op == "repo.list":
            return self._op_repo_list(args, security_context)
        if op == "repo.write_file":
            result = self._op_registry_tool(
                "repo.write_file",
                "write_file",
                args,
                turn_id,
                origin,
                security_context,
                grant,
                expected_approval_id,
                automatic_budget_reserved,
            )
            if result.success:
                self.retrieval_guard.invalidate()
            return result
        if op in {"repo.move", "repo.rename"}:
            return self._op_repo_move(op, args, turn_id, security_context)
        if op == "repo.delete":
            return self._op_repo_delete(args, turn_id, security_context)
        if op in {"repo.definition", "repo.hover", "repo.references_semantic", "repo.diagnostics", "repo.call_hierarchy", "repo.outline", "repo.ast_search", "security.scan"}:
            return self._semantic_dispatch(op, args, security_context)
        return super()._dispatch(
            op,
            args,
            turn_id,
            origin,
            security_context,
            capabilities,
            grant,
            expected_approval_id,
            automatic_budget_reserved,
        )


def __getattr__(name: str):
    try:
        return getattr(_core, name)
    except AttributeError as exc:
        raise AttributeError(name) from exc


__all__ = ["SafeRuntime", "SafeRuntimeResult", "RuntimeOperationSpec", "OPERATION_SPECS"]
