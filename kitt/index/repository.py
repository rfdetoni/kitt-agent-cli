"""Shared SQLite + FTS5 Repository Index manager."""

from __future__ import annotations

import os
import sqlite3
import hashlib
import heapq
import time
import re
import threading
import json
import weakref
import logging
from itertools import batched
from pathlib import Path
from typing import List, Dict, Any, Optional

from kitt.domain.discovery import is_metadata_path
from kitt.index.schema import INDEX_SCHEMA_SQL, setup_fts5_tables
from kitt.index.scanner import RepositoryScanner
from kitt.index.graph import RepositoryGraph
from kitt.index.parser_registry import ParserRegistry
from kitt.security.workspace_fs import (
    WorkspaceFileData, WorkspaceFileStat, WorkspaceFileSystem, WorkspaceNonRegularFile,
)
from kitt.security.workspace_scope import WorkspaceScopeRequired

INDEX_SCHEMA_VERSION = "4"
_SQL_BATCH = 256
_FILE_BATCH = 32
_BINARY = object()
TARGETED_REFRESH_PENDING = "files moved, changed or were unavailable during targeted reconciliation"
_FILE_COLUMNS = "file_id, path, mtime_ns, size_bytes, change_stamp, content_hash, parser_version, indexed_at"
INDEX_OPEN_BUSY_TIMEOUT_SECONDS = 2.0
logger = logging.getLogger(__name__)


class RepositoryIndex:
    """Shared single-instance SQLite repository index for workspace files, symbols, and graph."""

    def __init__(
        self,
        root_dir: str | Path,
        in_memory: bool = False,
        max_files: int = 20000,
        max_file_bytes: int = 512 * 1024,
        max_total_bytes: int = 256 * 1024 * 1024,
    ):
        self.root_path = Path(root_dir).resolve()
        self.in_memory = in_memory or (root_dir == ":memory:")
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes
        self.max_total_bytes = max_total_bytes
        self.workspace_fs = WorkspaceFileSystem(
            self.root_path, max_file_bytes=max(max_file_bytes, 8 * 1024 * 1024)
        )

        if self.in_memory:
            self.db_path = ":memory:"
            self._conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
        else:
            index_dir = self.root_path / ".kitt" / "index"
            index_dir.mkdir(parents=True, exist_ok=True)
            self.db_path = index_dir / "index.db"
            self._conn = sqlite3.connect(
                str(self.db_path), timeout=INDEX_OPEN_BUSY_TIMEOUT_SECONDS,
                check_same_thread=False,
            )
            self._conn.row_factory = sqlite3.Row

        self.has_fts5 = False
        self.graph = RepositoryGraph()
        self.parser_registry = ParserRegistry()
        self._lock = threading.RLock()
        self.last_search_error = ""
        self._background_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._build_lock = threading.Lock()
        self._closed = False
        self._finalizer = weakref.finalize(self, self._finalize_conn, self._conn, self._lock)
        self.storage_mode = "memory" if self.in_memory else "persistent"
        self.index_fallback_reason = ""
        try:
            self._init_db()
        except sqlite3.OperationalError as exc:
            # SQLite WAL supports readers alongside a writer, but startup
            # schema/metadata initialization writes to the index. A second
            # KITT instance must not crash because the daemon is indexing.
            if self.in_memory or not self._is_database_busy(exc):
                self._finalizer.detach()
                self._close_failed_initialization(self._conn)
                raise
            disk_path = self.db_path
            self._finalizer.detach()
            self._close_failed_initialization(self._conn)
            self._conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._finalizer = weakref.finalize(
                self, self._finalize_conn, self._conn, self._lock,
            )
            self.in_memory = True
            self.db_path = ":memory:"
            self.storage_mode = "memory_fallback"
            self.index_fallback_reason = "persistent index locked by another process"
            self.graph = RepositoryGraph()
            self.has_fts5 = False
            try:
                self._init_db()
            except BaseException:
                self._finalizer.detach()
                self._close_failed_initialization(self._conn)
                raise
            logger.warning(
                "Repository index %s is busy; using a process-local, "
                "non-persistent index. Check other KITT instances for this workspace.",
                disk_path,
            )

    @staticmethod
    def _is_database_busy(exc: sqlite3.OperationalError) -> bool:
        code = getattr(exc, "sqlite_errorcode", None)
        if isinstance(code, int) and (code & 0xFF) in (
            sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
        ):
            return True
        return "locked" in str(exc).lower() or "database is busy" in str(exc).lower()

    @staticmethod
    def _close_failed_initialization(conn: sqlite3.Connection) -> None:
        # Never checkpoint/truncate the disk WAL while another process owns
        # the writer lock; only dispose of our own incomplete connection.
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        conn.close()

    @staticmethod
    def _finalize_conn(conn: sqlite3.Connection, lock: threading.RLock) -> None:
        try:
            with lock:
                try:
                    conn.interrupt()
                except Exception:
                    pass
                try:
                    conn.rollback()
                except Exception:
                    pass
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except Exception:
                    pass
                conn.close()
        except Exception:
            pass

    def __enter__(self) -> "RepositoryIndex":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def _init_db(self) -> None:
        with self._lock:
            self._conn.executescript(INDEX_SCHEMA_SQL)
            self.has_fts5 = setup_fts5_tables(self._conn)
            with self._conn:
                columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(files)")}
                if "change_stamp" not in columns:
                    self._conn.execute("ALTER TABLE files ADD COLUMN change_stamp TEXT NOT NULL DEFAULT ''")
                self._set_meta_locked("schema_version", INDEX_SCHEMA_VERSION)
                self._set_meta_locked("parser_registry_version", self.parser_registry.version)
                self._conn.execute("INSERT OR IGNORE INTO index_meta (key, value) VALUES ('index_generation', '0')")
                self._conn.execute("INSERT OR IGNORE INTO index_meta (key, value) VALUES ('state', 'EMPTY')")
                self._set_meta_locked("workspace_identity", hashlib.sha256(str(self.root_path).encode("utf-8")).hexdigest()[:16])
                self._set_meta_locked("capabilities", json.dumps(self._capabilities(), sort_keys=True))
                self._prune_metadata_locked()
                self._ensure_fts_consistency_locked()
                self._restore_graph_locked()

    def _prune_metadata_locked(self) -> None:
        migrated = self._conn.execute(
            "SELECT value FROM index_meta WHERE key='metadata_discovery_version'"
        ).fetchone()
        if migrated is not None and migrated[0] == "2":
            return
        # Older releases could index the router profile via a full scan and
        # any metadata via targeted refresh. Purge before exposing cached FTS,
        # modules or graph, even if the next inventory is partial.
        files = [row["file_id"] for row in self._conn.execute(
            "SELECT file_id,path FROM files WHERE instr(lower(path), '.kitt') > 0"
        ) if is_metadata_path(row["path"])]
        modules = [row["module_id"] for row in self._conn.execute(
            "SELECT module_id,root_path,manifest_path FROM modules "
            "WHERE instr(lower(root_path), '.kitt') > 0 OR instr(lower(manifest_path), '.kitt') > 0"
        ) if is_metadata_path(row["root_path"]) or is_metadata_path(row["manifest_path"])]
        for file_id in files:
            self._delete_file_locked(file_id)
        self._conn.executemany("DELETE FROM modules WHERE module_id=?", [(item,) for item in modules])
        if files or modules:
            self._advance_generation_locked()
        self._set_meta_locked("metadata_discovery_version", "2")

    def _capabilities(self) -> Dict[str, bool]:
        return {
            "fts5": self.has_fts5,
            "git": (self.root_path / ".git").exists(),
            "kittignore": (self.root_path / ".kittignore").exists(),
            "stdlib_parser": True,
        }

    def _set_meta_locked(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO index_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def metadata(self) -> Dict[str, str]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM index_meta").fetchall()
            return {
                **{row["key"]: row["value"] for row in rows},
                "index_storage": self.storage_mode,
                "index_fallback_reason": self.index_fallback_reason,
            }

    def index_generation(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT value FROM index_meta WHERE key='index_generation'").fetchone()
            return int(row["value"]) if row else 0

    def close(self) -> None:
        # Lifecycle state must not use the SQLite lock: the background builder
        # can hold that lock while it is the very operation we need to cancel.
        with self._lifecycle_lock:
            if self._closed:
                return
            self._closed = True
            self._stop_event.set()
            thread = self._background_thread

        current = threading.current_thread()
        if thread and thread.is_alive() and thread is not current:
            # Scanner subprocesses are already bounded; cooperative cancellation
            # normally makes this return immediately. The timeout is only a
            # final guard against a pathological parser/OS stall.
            thread.join(timeout=8.0)

        if thread and thread.is_alive():
            # Never close SQLite while the background builder can still touch it.
            # Detach the weakref finalizer and transfer ownership to a tiny daemon
            # closer that waits for the worker without blocking application exit.
            self._finalizer.detach()
            threading.Thread(
                target=self._close_connection_after_thread,
                args=(thread, self._conn, self._lock),
                name="kitt-index-deferred-close",
                daemon=True,
            ).start()
            return

        self._finalize_conn(self._conn, self._lock)
        self._finalizer.detach()

    @staticmethod
    def _close_connection_after_thread(
        thread: threading.Thread, conn: sqlite3.Connection, lock: threading.RLock
    ) -> None:
        thread.join()
        RepositoryIndex._finalize_conn(conn, lock)

    def build_or_update(self) -> Dict[str, int]:
        """Serialize full scans; interactive SQLite reads retain their own lock."""
        with self._build_lock:
            return self._build_or_update()

    @staticmethod
    def _same_stat(row: sqlite3.Row | None, stat: WorkspaceFileStat) -> bool:
        return bool(row and stat.change_stamp and row["change_stamp"] == stat.change_stamp
                    and row["mtime_ns"] == stat.mtime_ns and row["size_bytes"] == stat.size)

    def _known_text(self, row: sqlite3.Row | None, stat: WorkspaceFileStat) -> bool:
        return self._same_stat(row, stat) and row["parser_version"] == self.parser_registry.adapter_for(
            self.root_path / stat.rel_path
        ).version

    def _read_file_stats(self, rel_path: str) -> WorkspaceFileStat | None:
        try:
            return self.workspace_fs.stat_regular(rel_path)
        except (OSError, ValueError):
            return None

    def _load_changed_file(
        self, rel_path: str, row: sqlite3.Row | None, adapter_version: str,
    ) -> tuple[WorkspaceFileData, str | None, Any]:
        # No parser or file read runs while holding the SQLite reader lock.
        data = self.workspace_fs.read(rel_path, max_bytes=self.max_file_bytes)
        if not data.complete:
            raise OSError("file read became incomplete")
        if b"\0" in data.content[:4096]:
            return data, None, _BINARY
        if row and row["content_hash"] == data.sha256 and row["parser_version"] == adapter_version:
            return data, None, None
        content = data.content.decode("utf-8", errors="ignore")
        return data, content, self.parser_registry.parse(self.root_path / rel_path, rel_path, content=content)

    @staticmethod
    def _same_data(stat: WorkspaceFileStat | None, data: WorkspaceFileData) -> bool:
        return bool(stat and stat.size == data.size and stat.mtime_ns == data.mtime_ns
                    and stat.change_stamp == data.change_stamp)

    def _build_or_update(self) -> Dict[str, int]:
        """Reconcile a safe inventory, reading and parsing changed content only."""
        scanner = RepositoryScanner(self.root_path)
        scan_started = time.time()
        with self._lock:
            previous = {row["path"]: row for row in self._conn.execute(f"SELECT {_FILE_COLUMNS} FROM files")}
            prior_state = self._conn.execute("SELECT value FROM index_meta WHERE key='state'").fetchone()[0]
        files = scanner.scan_file_stats(
            max_files=self.max_files, max_file_bytes=self.max_file_bytes, max_total_bytes=self.max_total_bytes,
            should_stop=self._stop_event.is_set,
            known_text=lambda info: self._same_stat(previous.get(info.rel_path), info),
        )
        if self._stop_event.is_set():
            return self.ready_stats()
        modules_found = scanner.detect_modules(should_stop=self._stop_event.is_set)
        if self._stop_event.is_set():
            return self.ready_stats()

        file_stats = {info.rel_path: info for info in files}
        module_records = self._prepare_modules(modules_found, previous, file_stats)
        impacted_source_ids: set[int] = set()
        changed_target_names: set[str] = set()
        graph_paths: set[str] = set()
        complete = len(files) < self.max_files and not scanner.byte_budget_exhausted
        # After an aborted bootstrap the file cache can be ahead of the graph.
        rebuild = not previous or prior_state in {"BOOTSTRAP", "DEGRADED"}
        with self._lock, self._conn:
            self._index_modules_locked(module_records)
            modules = self._module_rows_locked()
            self._set_meta_locked("state", "BOOTSTRAP")
        updated = deleted = 0
        unstable = False
        seen_paths = file_stats.keys()
        for batch in batched(files, self._file_batch_size()):
            changes = []
            for info in batch:
                if self._stop_event.is_set():
                    break
                rel = info.rel_path
                row = previous.get(rel)
                if self._known_text(row, info):
                    continue
                adapter = self.parser_registry.adapter_for(self.root_path / rel)
                try:
                    change = self._load_changed_file(rel, row, adapter.version)
                except (OSError, ValueError):
                    unstable = True
                    continue
                if change[2] is not _BINARY and self._same_data(self._read_file_stats(rel), change[0]):
                    changes.append((rel, row, adapter.version, change))
                else:
                    unstable = True
            if self._stop_event.is_set():
                break
            if not changes:
                continue
            with self._lock, self._conn:
                latest = self._rows_for_paths_locked(rel for rel, *_ in changes)
                for rel, row, adapter_version, (data, content, tags) in changes:
                    if latest.get(rel) != row:
                        # A targeted update won the race; never overwrite it with an older parse.
                        unstable = True
                        continue
                    if content is None:
                        self._set_file_stamp_locked(row["file_id"], data)
                        continue
                    if rebuild:
                        self._index_file_locked(rel, modules, data, content, tags, adapter_version)
                    else:
                        self._apply_file_locked(rel, row, modules, data, content, tags, adapter_version,
                                                impacted_source_ids, changed_target_names, graph_paths)
                    updated += 1

        if self._stop_event.is_set():
            with self._lock:
                return self._build_stats_locked(len(seen_paths), updated, 0)

        with self._lock, self._conn:
            if complete:
                stale = self._conn.execute("SELECT file_id, path, indexed_at FROM files")
                stale = [row for row in stale if row["path"] not in seen_paths and float(row["indexed_at"]) < scan_started]
                for row in stale:
                    if not rebuild:
                        self._note_removed_file_locked(row, impacted_source_ids, changed_target_names, graph_paths)
                    self._delete_file_locked(row["file_id"])
                    deleted += 1
            if rebuild:
                self._rebuild_reference_edges_locked()
            elif impacted_source_ids or changed_target_names:
                self._refresh_changed_edges_locked(impacted_source_ids, changed_target_names, graph_paths)
            if updated or deleted or (rebuild and previous):
                self._advance_generation_locked()
            self._set_meta_locked("state", "READY" if complete and not unstable else "PARTIAL")
            self._set_meta_locked("partial_reason", "repository scan file/byte limit reached" if not complete
                                  else "files moved or changed during reconciliation" if unstable else "")
            self._set_meta_locked("last_scan_at", str(time.time()))
            return self._build_stats_locked(len(files), updated, deleted)

    def _build_stats_locked(self, scanned: int, updated: int, deleted: int) -> Dict[str, Any]:
        generation_row = self._conn.execute(
            "SELECT value FROM index_meta WHERE key='index_generation'"
        ).fetchone()
        meta_rows = self._conn.execute("SELECT key, value FROM index_meta").fetchall()
        meta = {row["key"]: row["value"] for row in meta_rows}
        return {
            "scanned": scanned,
            "updated": updated,
            "deleted": deleted,
            "generation": int(generation_row["value"]) if generation_row else 0,
            "state": meta.get("state", "PARTIAL"),
            "freshness": meta.get("last_scan_at", ""),
            "partial_reason": meta.get("partial_reason", ""),
            "schema_version": meta.get("schema_version", ""),
        }

    def bootstrap_then_background(self, paths: List[str] | None = None, *, verify_paths=()) -> Dict[str, Any]:
        """Index explicit/recent paths now and schedule full indexing in background."""
        paths = list(dict.fromkeys(paths or []))
        stats = self.update_paths(paths, verify_paths=verify_paths) if paths else self._mark_bootstrap_partial("background index scheduled")
        self._mark_bootstrap_partial("background index in progress")
        meta = self.metadata()
        result = {
            **stats,
            "state": meta.get("state", "PARTIAL"),
            "partial_reason": meta.get("partial_reason", ""),
            "freshness": meta.get("last_scan_at", ""),
        }
        self._start_background_update()
        return result

    def ready_stats(self) -> Dict[str, int]:
        """Return current index state without traversing workspace."""
        meta = self.metadata()
        with self._lock:
            counts = self._conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        return {
            "scanned": 0,
            "updated": 0,
            "deleted": 0,
            "generation": self.index_generation(),
            "state": meta.get("state", "EMPTY"),
            "freshness": meta.get("last_scan_at", ""),
            "partial_reason": meta.get("partial_reason", ""),
            "schema_version": meta.get("schema_version", ""),
            "indexed_files": counts,
        }

    def wait_for_background(self, timeout: float = 5.0) -> None:
        thread = self._background_thread
        if thread and thread.is_alive():
            thread.join(timeout=timeout)

    def schedule_background_update(self) -> None:
        """Schedule a coalesced full reconciliation without blocking a turn."""
        self._start_background_update()

    def _start_background_update(self) -> None:
        with self._lifecycle_lock:
            if self._closed:
                return
            thread = self._background_thread
            if thread and thread.is_alive():
                return
            self._stop_event.clear()
            self._background_thread = threading.Thread(
                target=self._background_build, name="kitt-index-build", daemon=True
            )
            self._background_thread.start()

    def _background_build(self) -> None:
        if self._closed:
            return
        try:
            self.build_or_update()
        except Exception as exc:
            if self._closed:
                return
            try:
                with self._lock, self._conn:
                    self._set_meta_locked("state", "DEGRADED")
                    self._set_meta_locked("partial_reason", f"background index failed: {exc}")
            except Exception:
                pass

    def _mark_bootstrap_partial(self, reason: str) -> Dict[str, int]:
        with self._lock, self._conn:
            self._set_meta_locked("state", "PARTIAL")
            self._set_meta_locked("partial_reason", reason)
            self._set_meta_locked("last_scan_at", str(time.time()))
            generation = int(self._conn.execute("SELECT value FROM index_meta WHERE key='index_generation'").fetchone()["value"])
            meta = self.metadata()
        return {
            "scanned": 0,
            "updated": 0,
            "deleted": 0,
            "generation": generation,
            "state": meta["state"],
            "freshness": meta.get("last_scan_at", ""),
            "partial_reason": meta.get("partial_reason", ""),
            "schema_version": meta.get("schema_version", ""),
        }

    def _file_batch_size(self) -> int:
        return max(1, min(_FILE_BATCH, (8 * 1024 * 1024) // max(1, self.max_file_bytes)))

    def _rows_for_paths_locked(self, paths) -> dict[str, sqlite3.Row]:
        rows = {}
        for batch in batched(paths, _SQL_BATCH):
            slots = ",".join("?" for _ in batch)
            rows.update((row["path"], row) for row in self._conn.execute(
                f"SELECT {_FILE_COLUMNS} FROM files WHERE path IN ({slots})", batch,
            ))
        return rows

    def _set_file_stamp_locked(self, file_id: int, data: WorkspaceFileData) -> None:
        self._conn.execute(
            "UPDATE files SET mtime_ns=?, change_stamp=?, indexed_at=? WHERE file_id=?",
            (data.mtime_ns, data.change_stamp, str(time.time()), file_id),
        )

    def _advance_generation_locked(self) -> None:
        self._conn.execute(
            "UPDATE index_meta SET value=CAST(CAST(value AS INTEGER) + 1 AS TEXT) WHERE key='index_generation'"
        )

    def update_paths(self, paths: List[str], *, verify_paths=()) -> Dict[str, Any]:
        """Batch known paths without a workspace scan or parsing under the SQLite lock."""
        normalized: set[str] = set()
        for path in paths:
            if not path or os.path.isabs(path):
                continue
            try:
                normalized.add(self.workspace_fs.relative(path))
            except PermissionError:
                continue
        normalized.discard(".")
        verify = set(verify_paths)
        updated = deleted = 0
        ordered_paths = sorted(normalized, key=lambda rel: (rel not in verify, rel))
        candidates = ordered_paths[:self.max_files]
        retry_paths = set(ordered_paths[self.max_files:]) & verify
        limited = len(candidates) < len(normalized)
        unstable = False
        remaining_bytes = self.max_total_bytes
        with self._lock:
            modules = self._module_rows_locked()
        for batch in batched(candidates, self._file_batch_size()):
            if self._stop_event.is_set():
                break
            with self._lock:
                previous = self._rows_for_paths_locked(batch)
            changes = []
            removals = []
            for rel in batch:
                row = previous.get(rel)
                if is_metadata_path(rel):
                    if row:
                        removals.append(rel)
                    continue
                try:
                    stat = self.workspace_fs.stat_regular(rel)
                except (FileNotFoundError, NotADirectoryError, IsADirectoryError, WorkspaceNonRegularFile, WorkspaceScopeRequired):
                    if row:
                        removals.append(rel)
                    continue
                except (OSError, ValueError):
                    unstable = True
                    retry_paths.add(rel)
                    continue
                if stat.size > self.max_file_bytes:
                    if row:
                        removals.append(rel)
                    continue
                if rel not in verify and self._known_text(row, stat):
                    continue
                if stat.size > remaining_bytes:
                    limited = True
                    if rel in verify and stat.size <= self.max_total_bytes:
                        retry_paths.add(rel)
                    continue
                adapter = self.parser_registry.adapter_for(self.root_path / rel)
                remaining_bytes -= stat.size
                try:
                    change = self._load_changed_file(rel, row, adapter.version)
                except (OSError, ValueError):
                    # The file passed its initial stat: a read failure now is a
                    # transient observation, not evidence that it was deleted.
                    unstable = True
                    retry_paths.add(rel)
                    continue
                if not self._same_data(self._read_file_stats(rel), change[0]):
                    unstable = True
                    retry_paths.add(rel)
                    continue
                if change[2] is _BINARY:
                    if row:
                        removals.append(rel)
                else:
                    changes.append((rel, adapter.version, change))

            if not (changes or removals):
                continue
            impacted_source_ids: set[int] = set()
            changed_target_names: set[str] = set()
            graph_paths: set[str] = set()
            before = updated + deleted
            with self._lock, self._conn:
                latest = self._rows_for_paths_locked(batch)
                for rel in removals:
                    row = previous[rel]
                    if latest.get(rel) != row:
                        unstable = True
                        retry_paths.add(rel)
                        continue
                    self._note_removed_file_locked(row, impacted_source_ids, changed_target_names, graph_paths)
                    self._delete_file_locked(row["file_id"])
                    deleted += 1
                for rel, version, (data, content, tags) in changes:
                    row = previous.get(rel)
                    if latest.get(rel) != row:
                        unstable = True
                        retry_paths.add(rel)
                        continue
                    if content is None:
                        self._set_file_stamp_locked(row["file_id"], data)
                        continue
                    self._apply_file_locked(rel, row, modules, data, content, tags, version,
                                            impacted_source_ids, changed_target_names, graph_paths)
                    updated += 1
                if updated + deleted != before:
                    self._refresh_changed_edges_locked(impacted_source_ids, changed_target_names, graph_paths)
                    self._advance_generation_locked()
                    self._set_meta_locked("last_scan_at", str(time.time()))
        with self._lock, self._conn:
            stats = self._build_stats_locked(len(candidates), updated, deleted)
            if unstable and stats["state"] not in {"BOOTSTRAP", "DEGRADED"}:
                # Do not clear an unfinished full reconciliation's graph
                # recovery marker, even if a direct tool refresh was unstable.
                self._set_meta_locked("state", "PARTIAL")
                self._set_meta_locked("partial_reason", TARGETED_REFRESH_PENDING)
        if unstable:
            stats.update(state="PARTIAL", partial_reason=TARGETED_REFRESH_PENDING)
        elif limited:
            stats.update(state="PARTIAL", partial_reason="targeted file/byte limit reached")
        if retry_paths:
            stats["retry_paths"] = sorted(retry_paths)
        return stats

    def _target_names_locked(self, file_id: int) -> set[str]:
        return {name for row in self._conn.execute(
            "SELECT name, qualified_name FROM symbols WHERE file_id=?", (file_id,),
        ) for name in row if name}

    def _source_refs_locked(self, file_id: int) -> set[tuple[str, str]]:
        return {tuple(row) for row in self._conn.execute(
            "SELECT DISTINCT target_name, kind FROM refs WHERE file_id=?", (file_id,),
        )}

    def _note_removed_file_locked(self, row, impacted_ids, target_names, graph_paths) -> None:
        impacted_ids.add(row["file_id"])
        target_names.update(self._target_names_locked(row["file_id"]))
        graph_paths.add(row["path"])

    def _apply_file_locked(self, rel, row, modules, data, content, tags, version,
                           impacted_ids, target_names, graph_paths) -> None:
        old_targets = self._target_names_locked(row["file_id"]) if row else set()
        old_refs = self._source_refs_locked(row["file_id"]) if row else set()
        file_id = self._index_file_locked(rel, modules, data, content, tags, version)
        new_targets = self._target_names_locked(file_id)
        # Definition bodies/line shifts do not invalidate a file-level edge.
        target_names.update(old_targets ^ new_targets)
        if old_refs != self._source_refs_locked(file_id):
            impacted_ids.add(file_id)
            graph_paths.add(rel)

    def _refresh_changed_edges_locked(self, impacted_ids, target_names, graph_paths) -> None:
        for names in batched(sorted(target_names), _SQL_BATCH):
            slots = ",".join("?" for _ in names)
            impacted_ids.update(row["file_id"] for row in self._conn.execute(
                f"SELECT DISTINCT file_id FROM refs WHERE target_name IN ({slots})", names,
            ))
        if impacted_ids:
            self._refresh_reference_edges_for_sources_locked(impacted_ids, graph_paths)

    def _prepare_modules(self, modules, previous, file_stats):
        records = []
        for module in modules:
            manifest = module.get("manifest_path")
            digest = ""
            if manifest:
                rel = manifest.removeprefix("./")
                row = previous.get(rel)
                stat = file_stats.get(rel)
                if stat and self._same_stat(row, stat):
                    digest = row["content_hash"]
                else:
                    try:
                        digest = self.workspace_fs.read(rel, max_bytes=self.max_file_bytes).sha256
                    except (OSError, ValueError):
                        pass
            records.append((module["root_path"], module["kind"], manifest, digest))
        return records

    def _index_modules_locked(self, records) -> None:
        self._conn.executemany(
            """INSERT INTO modules(root_path,kind,manifest_path,content_hash) VALUES (?,?,?,?)
            ON CONFLICT(root_path) DO UPDATE SET kind=excluded.kind, manifest_path=excluded.manifest_path,
                content_hash=excluded.content_hash
            WHERE (kind,manifest_path,content_hash) IS NOT
                  (excluded.kind,excluded.manifest_path,excluded.content_hash)""",
            records,
        )

    def _module_rows(self) -> List[sqlite3.Row]:
        with self._lock:
            return self._module_rows_locked()

    def _module_rows_locked(self) -> List[sqlite3.Row]:
        return self._conn.execute("SELECT module_id, root_path FROM modules ORDER BY length(root_path) DESC").fetchall()

    def _index_file_locked(
        self, rel_path: str, modules: List[sqlite3.Row], file_data: WorkspaceFileData,
        content: str, tags: Any, parser_version: str,
    ) -> int:
        content_hash = file_data.sha256
        module_id = self._module_id_for_path(rel_path, modules)
        self._conn.execute(
            """
            INSERT INTO files (path, module_id, language, size_bytes, mtime_ns, change_stamp, content_hash, parser_version, indexed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                module_id=excluded.module_id,
                mtime_ns=excluded.mtime_ns,
                change_stamp=excluded.change_stamp,
                size_bytes=excluded.size_bytes,
                content_hash=excluded.content_hash,
                parser_version=excluded.parser_version,
                indexed_at=excluded.indexed_at
            """,
            (
                rel_path,
                module_id,
                Path(rel_path).suffix.lstrip("."),
                file_data.size,
                file_data.mtime_ns,
                file_data.change_stamp,
                content_hash,
                parser_version,
                str(time.time()),
            ),
        )
        file_id = self._conn.execute("SELECT file_id FROM files WHERE path=?", (rel_path,)).fetchone()["file_id"]
        self._conn.execute("DELETE FROM refs WHERE file_id=?", (file_id,))
        self._conn.execute("DELETE FROM symbols WHERE file_id=?", (file_id,))
        if self.has_fts5:
            # The FTS file_id column is UNINDEXED; delete by indexed rowid instead.
            self._conn.execute(
                "DELETE FROM fts_chunks WHERE rowid IN "
                "(SELECT chunk_id FROM chunks WHERE file_id=?)", (file_id,)
            )
        self._conn.execute("DELETE FROM chunks WHERE file_id=?", (file_id,))

        symbol_names = []
        if tags:
            # Bind references to the innermost enclosing definition without
            # scanning all symbols per reference. Resolve targets at read time:
            # changed/deleted targets cannot leave dangling symbol IDs.
            definitions = []
            for tag in sorted((t for t in tags.tags if t.kind == "def"), key=lambda t: t.line):
                end = max(tag.line, tag.end_line or tag.line)
                symbol_hash = hashlib.sha256(f"{content_hash}:{tag.name}:{tag.line}".encode("utf-8")).hexdigest()
                cur = self._conn.execute(
                    """
                    INSERT INTO symbols (file_id, name, qualified_name, kind, signature,
                                         start_line, end_line, symbol_hash)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (file_id, tag.name, tag.qualified_name or tag.name,
                     tag.sub_kind or "symbol", tag.signature, tag.line, end, symbol_hash),
                )
                definitions.append((tag.line, end, cur.lastrowid))
                symbol_names.append(tag.name)
            active = []
            offset = 0
            references = []
            for tag in sorted((t for t in tags.tags if t.kind == "ref"), key=lambda t: t.line):
                while offset < len(definitions) and definitions[offset][0] <= tag.line:
                    start, end, symbol_id = definitions[offset]
                    heapq.heappush(active, (end - start, -start, end, symbol_id))
                    offset += 1
                while active and active[0][2] < tag.line:
                    heapq.heappop(active)
                source = active[0][3] if active else None
                references.append((file_id, source, tag.name, tag.sub_kind or "ref", tag.line))
            self._conn.executemany(
                "INSERT INTO refs (file_id, source_symbol_id, target_name, kind, line) VALUES (?, ?, ?, ?, ?)",
                references,
            )

        lines = content.splitlines() or [""]
        symbol_text = " ".join(symbol_names)
        for start in range(0, len(lines), 200):
            chunk_lines = lines[start:start + 200]
            chunk_content = "\n".join(chunk_lines)
            chunk_hash = hashlib.sha256(chunk_content.encode("utf-8")).hexdigest()
            end_line = start + len(chunk_lines)
            cur = self._conn.execute(
                "INSERT INTO chunks (file_id, start_line, end_line, content, content_hash) VALUES (?, ?, ?, ?, ?)",
                (file_id, start + 1, end_line, chunk_content, chunk_hash),
            )
            chunk_id = cur.lastrowid
            if self.has_fts5:
                self._conn.execute(
                    "INSERT INTO fts_chunks(rowid, chunk_id, file_id, path, symbol_name, content) VALUES (?, ?, ?, ?, ?, ?)",
                    (chunk_id, chunk_id, file_id, rel_path, symbol_text, chunk_content),
                )
        return file_id

    def _delete_file_locked(self, file_id: int) -> None:
        if self.has_fts5:
            self._conn.execute(
                "DELETE FROM fts_chunks WHERE rowid IN "
                "(SELECT chunk_id FROM chunks WHERE file_id=?)", (file_id,)
            )
        self._conn.execute("DELETE FROM files WHERE file_id=?", (file_id,))

    def _ensure_fts_consistency_locked(self) -> None:
        if not self.has_fts5:
            return
        chunk_count = self._conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        fts_count = self._conn.execute("SELECT COUNT(*) FROM fts_chunks").fetchone()[0]
        mismatch = self._conn.execute(
            """
            SELECT 1
            FROM fts_chunks x
            LEFT JOIN chunks c ON c.chunk_id = x.chunk_id
            WHERE c.chunk_id IS NULL OR c.file_id != x.file_id
            LIMIT 1
            """
        ).fetchone()
        if chunk_count == fts_count and mismatch is None:
            return
        self._conn.execute("DELETE FROM fts_chunks")
        rows = self._conn.execute(
            """
            SELECT c.chunk_id, c.file_id, f.path, c.content,
                   COALESCE(group_concat(s.name, ' '), '') AS symbols
            FROM chunks c
            JOIN files f ON f.file_id = c.file_id
            LEFT JOIN symbols s ON s.file_id = c.file_id
            GROUP BY c.chunk_id, c.file_id, f.path, c.content
            """
        ).fetchall()
        self._conn.executemany(
            "INSERT INTO fts_chunks(rowid, chunk_id, file_id, path, symbol_name, content) VALUES (?, ?, ?, ?, ?, ?)",
            [(r["chunk_id"], r["chunk_id"], r["file_id"], r["path"], r["symbols"], r["content"]) for r in rows],
        )

    @staticmethod
    def _module_id_for_path(rel_path: str, modules: List[sqlite3.Row]) -> Optional[int]:
        for module in modules:
            root = module["root_path"]
            if root == "." or rel_path == root or rel_path.startswith(root.rstrip("/") + "/"):
                return module["module_id"]
        return None

    def _restore_graph_locked(self) -> None:
        """Restore the in-memory graph from persisted SQLite edges."""
        graph = RepositoryGraph()
        rows = self._conn.execute(
            """
            SELECT sf.path AS source_path, tf.path AS target_path, e.weight, e.kind
            FROM edges e
            JOIN files sf ON sf.file_id = e.source_file_id
            JOIN files tf ON tf.file_id = e.target_file_id
            """
        )
        for row in rows:
            graph.add_edge(
                row["source_path"], row["target_path"], row["weight"], row["kind"]
            )
        self.graph = graph

    def _rebuild_reference_edges(self) -> None:
        with self._lock, self._conn:
            self._rebuild_reference_edges_locked()

    def _refresh_reference_edges_for_sources_locked(
        self, source_file_ids: set[int], graph_paths: set[str],
    ) -> None:
        """Recompute only impacted outgoing edges; SQLite deduplicates the join."""
        for ids in batched(sorted(source_file_ids), _SQL_BATCH):
            placeholders = ",".join("?" for _ in ids)
            self._conn.execute(f"DELETE FROM edges WHERE source_file_id IN ({placeholders})", ids)
            self._conn.execute(
                f"""INSERT OR IGNORE INTO edges(source_file_id,target_file_id,kind,weight)
                SELECT DISTINCT r.file_id,s.file_id,r.kind,1.0 FROM refs r
                JOIN symbols s ON s.name=r.target_name OR s.qualified_name=r.target_name
                WHERE r.file_id IN ({placeholders}) AND r.file_id!=s.file_id""", ids,
            )
        for path in graph_paths:
            self.graph.remove_outgoing(path)
        for ids in batched(sorted(source_file_ids), _SQL_BATCH):
            placeholders = ",".join("?" for _ in ids)
            for row in self._conn.execute(f"SELECT path FROM files WHERE file_id IN ({placeholders})", ids):
                self.graph.remove_outgoing(row["path"])
            for edge in self._conn.execute(
                f"""SELECT sf.path AS source_path, tf.path AS target_path,e.weight
                FROM edges e JOIN files sf ON sf.file_id=e.source_file_id
                JOIN files tf ON tf.file_id=e.target_file_id
                WHERE e.source_file_id IN ({placeholders})""", ids,
            ):
                self.graph.add_edge(edge["source_path"], edge["target_path"], edge["weight"])

    def _rebuild_reference_edges_locked(self) -> None:
        self._conn.execute("DELETE FROM edges")
        self._conn.execute(
            """INSERT OR IGNORE INTO edges(source_file_id,target_file_id,kind,weight)
            SELECT DISTINCT r.file_id,s.file_id,r.kind,1.0 FROM refs r
            JOIN symbols s ON s.name=r.target_name OR s.qualified_name=r.target_name
            WHERE r.file_id!=s.file_id""",
        )
        self._restore_graph_locked()

    @staticmethod
    def _query_terms(query: str) -> List[str]:
        terms = re.findall(r"[A-Za-z0-9_.$#]{2,}", query)
        base_terms = list(terms)
        if len(base_terms) > 1:
            terms.append("_".join(base_terms))
            terms.extend("_".join(pair) for pair in zip(base_terms, base_terms[1:], strict=False))
        seen = set()
        terms = [term for term in terms if not (term in seen or seen.add(term))]
        return terms[:8]

    @classmethod
    def _fts_query(cls, query: str) -> str:
        terms = cls._query_terms(query)
        return " OR ".join(f'"{term.replace(chr(34), chr(34) + chr(34))}"' for term in terms)

    def search_text(self, query: str, limit: int = 20) -> List[Dict[str, Any]]:
        """Search code chunks using FTS5 or fallback lexical query."""
        with self._lock:
            results = []
            self.last_search_error = ""
            if self.has_fts5:
                try:
                    fts_query = self._fts_query(query)
                    if not fts_query:
                        return []
                    rows = self._conn.execute(
                        """
                        SELECT fts_chunks.path, fts_chunks.content, c.start_line, c.end_line, c.content_hash,
                               bm25(fts_chunks, 2.0, 2.5, 1.0) AS score
                        FROM fts_chunks
                        JOIN chunks c ON c.chunk_id = fts_chunks.chunk_id
                        WHERE fts_chunks MATCH ?
                        ORDER BY score
                        LIMIT ?
                        """,
                        (fts_query, limit)
                    ).fetchall()
                    for r in rows:
                        results.append({
                            "path": r["path"], "content": r["content"], "method": "fts5", "score": r["score"],
                            "start_line": r["start_line"], "end_line": r["end_line"], "content_hash": r["content_hash"],
                        })
                    return results
                except sqlite3.Error as exc:
                    self.last_search_error = f"fts5_error: {exc}"

            # Lexical fallback
            terms = self._query_terms(query)
            if not terms:
                return []
            where = " AND ".join("c.content LIKE ?" for _ in terms)
            rows = self._conn.execute(
                f"""
                SELECT f.path, c.content, c.start_line, c.end_line, c.content_hash
                FROM chunks c JOIN files f ON c.file_id = f.file_id
                WHERE {where}
                LIMIT ?
                """,
                tuple(f"%{term}%" for term in terms) + (limit,)
            ).fetchall()
            for r in rows:
                results.append({
                    "path": r["path"], "content": r["content"], "method": "lexical",
                    "start_line": r["start_line"], "end_line": r["end_line"], "content_hash": r["content_hash"],
                })
            return [r for r in results if r.get("path")]

    def search_symbol(self, symbol: str, limit: int = 20) -> List[Dict[str, Any]]:
        """Return chunks containing exact symbol definitions."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT f.path, s.name, s.qualified_name, s.kind, s.signature,
                       s.start_line AS symbol_start, s.end_line AS symbol_end,
                       c.content, c.start_line, c.end_line, c.content_hash
                FROM symbols s
                JOIN files f ON f.file_id = s.file_id
                JOIN chunks c ON c.file_id = f.file_id
                     AND c.start_line <= s.start_line AND c.end_line >= s.start_line
                WHERE s.name = ? OR s.qualified_name = ?
                ORDER BY s.start_line
                LIMIT ?
                """,
                (symbol, symbol, limit),
            ).fetchall()
            results = []
            for row in rows:
                content = self._read_line_range(row["path"], row["symbol_start"], row["symbol_end"])
                results.append({
                    "path": row["path"],
                    "symbol": row["name"],
                    "qualified_name": row["qualified_name"],
                    "kind": row["kind"],
                    "signature": row["signature"],
                    "content": content or row["content"],
                    "method": "symbol",
                    "start_line": row["symbol_start"],
                    "end_line": row["symbol_end"],
                    "content_hash": hashlib.sha256((content or row["content"]).encode("utf-8")).hexdigest(),
                })
            return results

    def _read_line_range(self, rel_path: str, start_line: int, end_line: int) -> str:
        """Read only an indexed symbol range through the workspace boundary."""
        try:
            data = self.workspace_fs.read(rel_path, max_bytes=self.max_file_bytes)
        except (FileNotFoundError, IsADirectoryError, PermissionError, ValueError, OSError):
            return ""
        lines = data.content.decode("utf-8", errors="ignore").splitlines()
        start = max(1, int(start_line)) - 1
        end = max(start, int(end_line))
        return "\n".join(lines[start:end])

    def find_symbol_location(self, symbol: str, path: str | None = None) -> Optional[Dict[str, Any]]:
        """Return first indexed definition location for symbol, optionally constrained to path."""
        with self._lock:
            params: list[Any] = [symbol, symbol]
            path_filter = ""
            if path:
                path_filter = " AND f.path = ?"
                params.append(path)
            params.append(1)
            row = self._conn.execute(
                f"""
                SELECT f.path, s.name, s.qualified_name, s.kind, s.start_line, s.end_line, s.symbol_hash
                FROM symbols s
                JOIN files f ON f.file_id = s.file_id
                WHERE (s.name = ? OR s.qualified_name = ?){path_filter}
                ORDER BY
                    CASE WHEN s.qualified_name = ? THEN 0 ELSE 1 END,
                    length(f.path),
                    s.start_line
                LIMIT ?
                """,
                (*params[:-1], symbol, params[-1]),
            ).fetchone()
            if not row:
                return None
            return {
                "path": row["path"],
                "symbol": row["name"],
                "qualified_name": row["qualified_name"],
                "kind": row["kind"],
                "start_line": row["start_line"],
                "end_line": row["end_line"],
                "symbol_hash": row["symbol_hash"],
            }

    def impact_dependents(self, changed_paths: list[str]) -> tuple[str, ...] | None:
        """Bounded reverse-reference walk. None disables graph-based triage.

        File edges are inferred, not proof of complete test coverage. Never
        build, reparse or refresh the graph on the post-edit verification path.
        """
        limit, depth = 96, 3
        try:
            roots = tuple(sorted({self.workspace_fs.relative(path) for path in changed_paths}))
        except (ValueError, OSError):
            return None
        if not roots or len(roots) > 64:
            return None
        with self._lock:
            meta = self.metadata()
            if meta.get("state") != "READY" or set(self._rows_for_paths_locked(roots)) != set(roots):
                return None
            visited = set(roots)
            found = []
            layer = roots
            for _ in range(depth):
                following = set()
                for node in layer:
                    parents = self.graph.rev_adj.get(node, ())
                    # Avoid sorting or walking a high-fanout adjacency in a
                    # verification request. Incomplete walks use existing checks.
                    if len(parents) > limit:
                        return None
                    following.update(parent for parent, _ in parents if parent not in visited)
                    if len(visited) + len(following) > limit:
                        return None
                if not following:
                    return tuple(found)
                layer = tuple(sorted(following))
                visited.update(layer)
                found.extend(layer)
            if any(
                len(parents) > limit or any(parent not in visited for parent, _ in parents)
                for node in layer if (parents := self.graph.rev_adj.get(node))
            ):
                return None
            return tuple(found)

    def diagnostic_index_slice(self, path: str, line: int) -> dict | None:
        """Snapshot exact source coordinates and inferred call edges separately."""
        from kitt.index.symbol_graph import traverse

        with self._lock:
            if self.metadata().get("state") != "READY":
                return None
            row = self._conn.execute(
                """SELECT s.symbol_id, s.qualified_name, s.name, s.start_line,
                          s.end_line, f.path, f.content_hash
                   FROM files f JOIN symbols s USING(file_id)
                   WHERE f.path=? AND s.start_line<=? AND s.end_line>=?
                   ORDER BY s.end_line-s.start_line, s.start_line DESC, s.symbol_id
                   LIMIT 1""",
                (path, line, line),
            ).fetchone()
            if row is None:
                return None
            span = dict(row)
            return {"span": span, "edges": traverse(self._conn, [span], "both", depth=2, limit=8)}

    def symbol_signatures(self, query: str = "", path: str = "", limit: int = 50, *, exact: bool = False) -> List[Dict[str, Any]]:
        """Return metadata only; do not load source or arbitrary file chunks."""
        from kitt.index.symbol_graph import symbols
        with self._lock:
            return symbols(self._conn, query, path, limit, exact=exact)

    def symbol_graph(self, query: str = "", *, path: str = "", direction: str = "both",
                     depth: int = 1, limit: int = 50) -> List[Dict[str, Any]]:
        from kitt.index.symbol_graph import symbols, traverse
        with self._lock:
            roots = symbols(self._conn, query, path, limit=min(20, limit), exact=bool(query))
            if query:
                normalized = query.replace("::", ".")
                roots = [row for row in roots if normalized in (row["name"], row["qualified_name"])]
            return traverse(self._conn, roots, direction, depth, limit)

    def symbol_graph_for_ids(self, symbol_ids: List[int], *, direction: str = "both",
                             depth: int = 1, limit: int = 50) -> List[Dict[str, Any]]:
        """Traverse selected internal symbol IDs once; no second repository scan."""
        from kitt.index.symbol_graph import traverse
        ids = list(dict.fromkeys(int(value) for value in symbol_ids))[:20]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        with self._lock:
            rows = self._conn.execute(
                f"""SELECT s.*, f.path FROM symbols s JOIN files f ON f.file_id=s.file_id
                    WHERE s.symbol_id IN ({placeholders})""", ids,
            ).fetchall()
            by_id = {row["symbol_id"]: dict(row) for row in rows}
            roots = [by_id[symbol_id] for symbol_id in ids if symbol_id in by_id]
            return traverse(self._conn, roots, direction, depth, limit)

    def symbol_body(self, query: str, path: str = "", *, max_bytes: int = 128 * 1024) -> List[Dict[str, Any]]:
        """Read only current source for exact matches; stale ranges are rejected."""
        normalized = query.replace("::", ".")
        rows = self.symbol_signatures(normalized, path, limit=20, exact=True)
        exact = [row for row in rows if normalized in (row["name"], row["qualified_name"])]
        self.update_paths(list(dict.fromkeys(row["path"] for row in exact)))
        with self._lock:
            rows = self.symbol_signatures(normalized, path, limit=20, exact=True)
            result = []
            snapshots = {}
            remaining = max(0, min(max_bytes, 128 * 1024))
            for row in rows:
                if normalized not in (row["name"], row["qualified_name"]):
                    continue
                if remaining == 0:
                    result.append({**row, "content_omitted": "body exceeds byte budget"})
                    continue
                rel = row["path"]
                if rel not in snapshots:
                    try:
                        snapshots[rel] = self.workspace_fs.read(rel, max_bytes=self.max_file_bytes)
                    except (OSError, ValueError, PermissionError):
                        snapshots[rel] = None
                data = snapshots[rel]
                if data is None:
                    continue
                expected = self._conn.execute("SELECT content_hash FROM files WHERE path=?", (rel,)).fetchone()
                if not expected or expected[0] != data.sha256:
                    continue
                lines = data.content.decode("utf-8", errors="ignore").splitlines()
                body = "\n".join(lines[row["start_line"]-1:row["end_line"]])
                size = len(body.encode("utf-8"))
                if size > remaining:
                    result.append({**row, "content_omitted": "body exceeds byte budget"})
                    continue
                remaining -= size
                result.append({**row, "content": body})
            return result

    def repository_map(self, mode: str = "workspace", query: str = "", path: str = "", limit: int = 80) -> List[Dict[str, Any]]:
        """Return compact indexed repository facts for tool-facing maps."""
        mode = mode or "workspace"
        limit = max(1, min(limit, 500))
        with self._lock:
            if mode == "workspace":
                rows = self._conn.execute(
                    """
                    SELECT m.root_path, m.kind, m.manifest_path, COUNT(f.file_id) AS files
                    FROM modules m
                    LEFT JOIN files f ON f.module_id = m.module_id
                    GROUP BY m.module_id
                    ORDER BY m.root_path
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
                return [dict(row) for row in rows]

            if mode == "module":
                root = path or query or "."
                rows = self._conn.execute(
                    """
                    SELECT f.path, COUNT(s.symbol_id) AS symbols
                    FROM files f
                    LEFT JOIN symbols s ON s.file_id = f.file_id
                    WHERE ? = '.' OR f.path = ? OR f.path LIKE ?
                    GROUP BY f.file_id
                    ORDER BY f.path
                    LIMIT ?
                    """,
                    (root, root, root.rstrip("/") + "/%", limit),
                ).fetchall()
                return [dict(row) for row in rows]

            if mode == "symbol":
                like = f"%{query}%"
                rows = self._conn.execute(
                    """
                    SELECT f.path, s.name, s.qualified_name, s.kind, s.signature, s.start_line, s.end_line
                    FROM symbols s
                    JOIN files f ON f.file_id = s.file_id
                    WHERE ? = '' OR s.name LIKE ? OR s.qualified_name LIKE ? OR f.path = ?
                    ORDER BY s.name, f.path, s.start_line
                    LIMIT ?
                    """,
                    (query, like, like, path or query, limit),
                ).fetchall()
                return [dict(row) for row in rows]

            if mode == "impact":
                target = path
                if query and not target:
                    loc = self.find_symbol_location(query)
                    target = loc["path"] if loc else query
                rows = self._conn.execute(
                    """
                    SELECT sf.path AS source, tf.path AS target, e.kind, e.weight
                    FROM edges e
                    JOIN files sf ON sf.file_id = e.source_file_id
                    JOIN files tf ON tf.file_id = e.target_file_id
                    WHERE sf.path = ? OR tf.path = ?
                    ORDER BY sf.path, tf.path
                    LIMIT ?
                    """,
                    (target, target, limit),
                ).fetchall()
                return [dict(row) for row in rows]

        return []

    def resolve_unique_path(self, name: str) -> Optional[str]:
        """Resolve a bare filename to its indexed path only when uniquely present."""
        if not isinstance(name, str):
            return None
        candidate = name.strip()
        if (
            not candidate
            or len(candidate) > 256
            or "/" in candidate
            or "\\" in candidate
            or ".." in candidate
            or "\x00" in candidate
        ):
            return None
        escaped = candidate.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self._lock:
            rows = self._conn.execute(
                "SELECT path FROM files WHERE path = ? OR path LIKE ? ESCAPE '\\' LIMIT 2",
                (candidate, f"%/{escaped}"),
            ).fetchall()
        if len(rows) == 1:
            return str(rows[0]["path"])
        return None
