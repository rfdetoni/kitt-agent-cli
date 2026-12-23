from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import fallback
from kitt.domain.discovery import is_metadata_path
from kitt.security.workspace_fs import WorkspaceFileSystem


@dataclass(frozen=True)
class NativeEngineStatus:
    backend: str
    version: str
    available: bool
    detail: str = ""


class NativeCodeEngine:
    """Stable Python-facing KITT code-intelligence API with native-first fallback."""

    def __init__(self, root_dir: str):
        self.root = Path(root_dir).resolve()
        self._native: Any = None
        self._native_module: Any = None
        try:
            import kitt_native  # type: ignore
            self._native_module = kitt_native
            self._native = kitt_native.Engine(str(self.root))
            self.status = NativeEngineStatus(
                "rust", str(getattr(kitt_native, "ENGINE_VERSION", "unknown")), True
            )
        except Exception as exc:
            self.status = NativeEngineStatus("python", "fallback-v1", False, str(exc))

    @staticmethod
    def _loads(value: Any) -> Any:
        return json.loads(value) if isinstance(value, str) else value

    @staticmethod
    def _metadata_free_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [row for row in rows if not is_metadata_path(row.get("path", ""))]

    def search(self, query: str, **kwargs: Any) -> dict[str, Any]:
        if self._native is not None:
            result = self._loads(
                self._native.search(
                    query,
                    bool(kwargs.get("regex", False)),
                    bool(kwargs.get("case_sensitive", False)),
                    int(kwargs.get("max_results", 50)),
                    int(kwargs.get("max_per_file", 8)),
                    int(kwargs.get("context_lines", 1)),
                    int(kwargs.get("token_budget", 1200)),
                )
            )
            hits = result.get("hits", [])
            visible = self._metadata_free_rows(hits)
            if len(visible) != len(hits):
                # Native versions predating this policy may have spent part
                # of their bounded scan on runtime metadata. Do not claim
                # full visible coverage or count the hidden matches.
                result.update(hits=visible, matched_files=len({row["path"] for row in visible}),
                              total_matches_seen=len(visible), omitted_matches=1,
                              complete_file_scan=False, metadata_filtered=True)
            return result
        return fallback.search(self.root, query, **kwargs)

    def find_symbols(self, query: str, limit: int = 50) -> list[dict[str, Any]]:
        if self._native is not None:
            return self._metadata_free_rows(self._loads(self._native.find_symbols(query, limit)))
        return fallback.find_symbols(self.root, query, limit)

    def read_symbol(self, symbol_id: str) -> dict[str, Any] | None:
        if "::" in symbol_id:
            fs = WorkspaceFileSystem(self.root)
            relative = fs.relative(symbol_id.split("::", 1)[0])
            try:
                fs.stat_regular(relative)
            except FileNotFoundError:
                return None
        if self._native is not None:
            return self._loads(self._native.read_symbol(symbol_id))
        return fallback.read_symbol(self.root, symbol_id)

    def invalidate_path(self, path: str) -> None:
        if self._native is not None:
            self._native.invalidate_path(WorkspaceFileSystem(self.root).relative(path))

    def symbol_index_status(self) -> dict[str, Any]:
        if self._native is not None:
            return self._loads(self._native.symbol_index_status())
        return {"backend": "python"}

    def references(self, symbol_id: str, limit: int = 100) -> list[dict[str, Any]]:
        if self._native is not None:
            return self._metadata_free_rows(self._loads(self._native.references(symbol_id, limit)))
        return fallback.references(self.root, symbol_id, limit)

    def dependency_edges(self, max_symbols: int = 10000) -> dict[str, list[str]]:
        if self._native is not None:
            edges = self._loads(self._native.dependency_edges(max_symbols))
            return {
                source: visible for source, targets in edges.items()
                if not is_metadata_path(source.split("::", 1)[0])
                and (visible := [target for target in targets
                                 if not is_metadata_path(target.split("::", 1)[0])])
            }
        return fallback.dependency_edges(self.root, max_symbols)

    def replace_symbol(
        self,
        symbol_id: str,
        replacement: str,
        expected_hash: str | None = None,
        validate_syntax: bool = True,
    ) -> dict[str, Any]:
        if self._native is not None:
            return self._loads(
                self._native.replace_symbol(
                    symbol_id, replacement, expected_hash, validate_syntax
                )
            )
        return fallback.replace_symbol(
            self.root, symbol_id, replacement, expected_hash, validate_syntax
        )

    def replace_block(
        self,
        path: str,
        search: str,
        replacement: str,
        expected_file_hash: str | None = None,
        validate_syntax: bool = True,
    ) -> dict[str, Any]:
        if self._native is not None and hasattr(self._native, "replace_block"):
            return self._loads(
                self._native.replace_block(
                    path,
                    search,
                    replacement,
                    expected_file_hash,
                    validate_syntax,
                )
            )
        return fallback.replace_block(
            self.root,
            path,
            search,
            replacement,
            expected_file_hash,
            validate_syntax,
        )

    def read_file(
        self,
        path: str,
        *,
        start_line: int = 1,
        end_line: int | None = None,
        max_bytes: int = 4 * 1024 * 1024,
        token_budget: int = 1200,
        start_byte: int | None = None,
    ) -> dict[str, Any]:
        if self._native is None:
            raise RuntimeError("native workspace read is unavailable")
        return self._loads(
            self._native.read_file(
                path, start_line, end_line, max_bytes, token_budget, **({"start_byte": start_byte} if start_byte is not None else {})
            )
        )

    def list_files(
        self,
        path: str = ".",
        *,
        limit: int = 100,
        token_budget: int = 600,
    ) -> dict[str, Any]:
        if self._native is None:
            raise RuntimeError("native workspace listing is unavailable")
        result = self._loads(self._native.list_files(path, limit, token_budget))
        if not is_metadata_path(path):
            for name in ("entries", "files"):
                rows = result.get(name)
                if isinstance(rows, list):
                    visible = [row for row in rows if not is_metadata_path(
                        row.get("path", "") if isinstance(row, dict) else row
                    )]
                    if len(visible) != len(rows):
                        result.update({name: visible, "truncated": True, "metadata_filtered": True})
        return result

    def compress_output(
        self,
        argv: list[str],
        stdout: str,
        stderr: str,
        returncode: int,
        token_budget: int = 1200,
    ) -> dict[str, Any]:
        if self._native_module is not None:
            return self._loads(
                self._native_module.compress_output(
                    argv, stdout, stderr, returncode, token_budget
                )
            )
        return fallback.compress_output(argv, stdout, stderr, returncode, token_budget=token_budget)
