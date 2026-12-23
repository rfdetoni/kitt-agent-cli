from __future__ import annotations

import time
import sqlite3
import threading
from pathlib import Path, PurePosixPath
from typing import List

from kitt.context.cache import ContextCache
from kitt.context.compiler import CompiledContext, ContextCompiler
from kitt.context.query_plan import QueryPlan, QueryPlanner
from kitt.context.retrieval import HybridRetrievalPipeline
from kitt.context.rag.config import RagConfig
from kitt.context_engine.parser import SymbolParser
from kitt.domain.discovery import is_metadata_path
from kitt.domain.entities import ContextBlock, TaskFocus
from kitt.index.repository import RepositoryIndex, TARGETED_REFRESH_PENDING

IGNORED_DIRS = {
    ".git", ".kitt", "node_modules", "__pycache__", "dist", "build",
    "coverage", ".venv", "venv", ".idea", ".vscode",
}


class ContextEngine:
    """Incremental Context Engine facade with freshness-aware hybrid Code-RAG."""

    def __init__(
        self,
        repository_index=None,
        persistence_enabled: bool = True,
        cache: ContextCache | None = None,
        refresh_interval_seconds: float = 60.0,
        rag_config: RagConfig | None = None,
    ):
        self.parser = SymbolParser()
        self.index = repository_index
        self._owns_index = repository_index is None
        self.persistence_enabled = persistence_enabled
        self.compiler = ContextCompiler()
        self.rag_config = rag_config
        self.cache = cache or ContextCache()
        self.refresh_interval_seconds = max(0.0, float(refresh_interval_seconds))
        self._last_refresh_monotonic = 0.0
        self._dirty_paths: set[str] = set()
        self._dirty_lock = threading.Lock()
        self._workspace_dirty = False
        self._retrieval: HybridRetrievalPipeline | None = None
        self._retrieval_index_identity: int | None = None
        self.last_compiled_context: CompiledContext | None = None
        self.last_build_stats: dict[str, object] = {}

    def __enter__(self) -> "ContextEngine":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def close(self) -> None:
        """Release the active repository index and retrieval state.

        A ContextEngine is the lifecycle boundary for its active index even when
        that index was injected by a composition root. RepositoryIndex.close()
        is idempotent, so higher-level owners may safely close it again. This is
        especially important on Windows, where an open SQLite handle prevents
        workspace/temp-directory cleanup.
        """
        index = self.index
        self.index = None
        try:
            if index is not None:
                index.close()
        finally:
            self._retrieval = None
            self._retrieval_index_identity = None
            with self._dirty_lock:
                self._dirty_paths.clear()
                self._workspace_dirty = False
            self.cache.clear()

    def mark_dirty(self, paths: List[str] | set[str] | tuple[str, ...]) -> None:
        """Record workspace paths changed by KITT-owned mutations."""
        normalized = set()
        for path in paths:
            if not path:
                continue
            relative = PurePosixPath(str(path).replace("\\", "/"))
            if (not relative.is_absolute() and ".." not in relative.parts and relative.parts
                    and not is_metadata_path(relative)):
                normalized.add(relative.as_posix())
        if not normalized:
            return
        with self._dirty_lock:
            self._dirty_paths.update(normalized)

    def mark_workspace_dirty(self) -> None:
        """Coalesce opaque shell changes until the next context retrieval."""
        with self._dirty_lock:
            self._workspace_dirty = True
        self.cache.clear()

    def _take_dirty_paths(self) -> tuple[list[str], bool]:
        with self._dirty_lock:
            paths = sorted(self._dirty_paths)
            dirty = self._workspace_dirty
            self._dirty_paths.clear()
            self._workspace_dirty = False
            return paths, dirty

    def extract_task_focus(self, task_description: str) -> TaskFocus:
        if not task_description:
            return TaskFocus()
        plan = QueryPlanner.plan(task_description)
        return TaskFocus(
            focus_files=list(plan.exact_paths),
            focus_symbols=list(plan.exact_symbols),
        )

    def _ensure_index(self, root_path: Path) -> RepositoryIndex:
        if self.index is not None and self.index.root_path == root_path:
            return self.index
        if self._owns_index and self.index is not None:
            self.index.close()
        self.index = RepositoryIndex(root_path, in_memory=not self.persistence_enabled)
        self._owns_index = True
        self._retrieval = None
        self._retrieval_index_identity = None
        self._last_refresh_monotonic = 0.0
        self.cache.clear()
        return self.index

    def _get_retrieval(self) -> HybridRetrievalPipeline:
        assert self.index is not None
        identity = id(self.index)
        if self._retrieval is None or self._retrieval_index_identity != identity:
            self._retrieval = HybridRetrievalPipeline(self.index, rag_config=self.rag_config)
            self._retrieval_index_identity = identity
        return self._retrieval

    def prewarm_existing_index(self) -> bool:
        """Overlap an already due reconciliation with an auxiliary model call.

        No new index, cold full scan, dirty-path consumption or foregound
        SQLite query. The normal retrieval phase still owns freshness.
        """
        index = self.index
        with self._dirty_lock:
            dirty = self._workspace_dirty or bool(self._dirty_paths)
        if index is None or dirty or self._last_refresh_monotonic <= 0:
            return False
        now = time.monotonic()
        if now - self._last_refresh_monotonic < self.refresh_interval_seconds:
            return False
        index.schedule_background_update()
        self._last_refresh_monotonic = now
        return True

    def _refresh_index(
        self,
        bootstrap_paths: list[str],
    ) -> dict[str, object]:
        assert self.index is not None
        generation = self.index.index_generation()
        now = time.monotonic()
        dirty_paths, workspace_dirty = self._take_dirty_paths()
        targeted_paths = list(dict.fromkeys([*bootstrap_paths, *dirty_paths]))

        if workspace_dirty:
            # An arbitrary shell command may change untracked files too. The
            # existing bounded reconciler checks metadata, reparses only changes.
            try:
                stats = self.index.build_or_update()
            except (sqlite3.Error, OSError, RuntimeError):
                self.mark_workspace_dirty()
                return {**self.index.ready_stats(), "state": "DEGRADED", "partial_reason": "workspace reconciliation failed"}
            # A full scan does not substitute for exact verification of an
            # explicit mutation receipt (e.g. on a filesystem with coarse stamps).
            self.mark_dirty(dirty_paths)
            self._last_refresh_monotonic = now
            return stats

        if generation == 0:
            if targeted_paths:
                stats = (self.index.bootstrap_then_background(targeted_paths, verify_paths=dirty_paths)
                         if dirty_paths else self.index.bootstrap_then_background(targeted_paths))
                self.mark_dirty(stats.get("retry_paths", ()))
            else:
                stats = self.index.build_or_update()
            self._last_refresh_monotonic = now
            return stats

        reconciliation_due = (
            self.refresh_interval_seconds == 0
            or now - self._last_refresh_monotonic >= self.refresh_interval_seconds
        )

        if targeted_paths:
            # Known mutations are checked by exact digest. Plain working-set
            # refreshes may use the cheaper filesystem change stamp.
            try:
                stats = (self.index.update_paths(targeted_paths, verify_paths=dirty_paths)
                         if dirty_paths else self.index.update_paths(targeted_paths))
            except (sqlite3.Error, OSError, RuntimeError):
                self.mark_dirty(dirty_paths)
                return {**self.index.ready_stats(), "state": "DEGRADED", "partial_reason": "path reconciliation failed"}
            self.mark_dirty(stats.get("retry_paths", ()))
            if reconciliation_due or stats.get("state") == "PARTIAL":
                self.index.schedule_background_update()
                self._last_refresh_monotonic = now
            return stats

        stats = self.index.ready_stats()
        if reconciliation_due or stats.get("partial_reason") == TARGETED_REFRESH_PENDING:
            self.index.schedule_background_update()
            self._last_refresh_monotonic = now
        return stats

    def _cache_namespace(self, root_path: Path, retrieval: HybridRetrievalPipeline) -> str:
        config = getattr(retrieval, "rag_config", None)
        fingerprint = config.fingerprint() if config is not None and hasattr(config, "fingerprint") else "default"
        return f"{root_path}:{fingerprint}"

    def get_relevant_context(
        self,
        task_description: str,
        max_tokens: int = 2048,
        root_dir: str = ".",
        working_set_paths: List[str] | None = None,
        query_plan: QueryPlan | None = None,
        *,
        compact: bool = False,
    ) -> List[ContextBlock]:
        started = time.monotonic()
        root_path = Path(root_dir).resolve()
        index = self._ensure_index(root_path)
        plan = query_plan or QueryPlanner.plan(task_description, token_budget=max_tokens)
        working_set = [path for path in (working_set_paths or []) if not is_metadata_path(path)]
        bootstrap_paths = list(dict.fromkeys([*plan.exact_paths, *working_set]))

        stats = self._refresh_index(bootstrap_paths)
        retrieval = self._get_retrieval()
        namespace = f"{self._cache_namespace(root_path, retrieval)}:{plan!r}:compact={compact}"
        generation = int(stats["generation"]) if "generation" in stats else index.index_generation()

        if not working_set and stats.get("state") == "READY":
            cached = self.cache.get(
                task_description,
                generation,
                max_tokens,
                namespace=namespace,
            )
            if cached is not None:
                self.last_compiled_context = cached
                self.last_build_stats = {
                    **stats,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "selected": cached.selected_count,
                    "rejected": cached.rejected_count,
                    "tokens": cached.total_tokens,
                    "coverage": cached.quality.coverage,
                    "degraded": cached.quality.degraded,
                    "cache_hit": True,
                    "retrieval": {},
                }
                if not cached.text:
                    return []
                return [
                    ContextBlock(
                        path="ContextPack",
                        content=cached.text,
                        token_count=cached.total_tokens,
                    )
                ]

        selected, rejected, plan = retrieval.retrieve_with_rejections(
            task_description,
            explicit_files=set(plan.exact_paths),
            max_tokens=max_tokens,
            plan=plan,
            working_set_paths=set(working_set),
        )
        compiled = self.compiler.compile(
            plan,
            selected,
            rejected,
            generation=generation,
            partial=stats.get("state") in {"PARTIAL", "DEGRADED", "BOOTSTRAP"},
            compact=compact,
        )
        # The selector estimates individual evidence cost; JSON metadata and
        # paths also count. Trim complete atoms locally, never ask an LLM to
        # compact the pack or cut JSON mid-record.
        while selected and compiled.total_tokens > max_tokens:
            excess = compiled.total_tokens - max_tokens
            average = max(1, compiled.total_tokens // len(selected))
            drop = max(1, (excess + average - 1) // average)
            drop = min(drop, len(selected))
            rejected = [*rejected, *selected[-drop:]]
            selected = selected[:-drop]
            compiled = self.compiler.compile(
                plan, selected, rejected, generation=generation,
                partial=stats.get("state") in {"PARTIAL", "DEGRADED", "BOOTSTRAP"},
                compact=compact,
            )
        if compiled.total_tokens > max_tokens:
            from dataclasses import replace
            compiled = replace(compiled, text="", total_tokens=0)
        self.last_compiled_context = compiled
        if not working_set and stats.get("state") == "READY":
            self.cache.put(
                task_description,
                generation,
                compiled,
                max_tokens,
                namespace=namespace,
            )
        self.last_build_stats = {
            **stats,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "selected": compiled.selected_count,
            "rejected": compiled.rejected_count,
            "tokens": compiled.total_tokens,
            "coverage": compiled.quality.coverage,
            "degraded": compiled.quality.degraded,
            "cache_hit": False,
            "retrieval": retrieval.last_retrieval_stats,
        }
        if not compiled.text:
            return []
        return [
            ContextBlock(
                path="ContextPack",
                content=compiled.text,
                token_count=compiled.total_tokens,
            )
        ]
