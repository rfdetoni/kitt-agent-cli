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
from pathlib import Path
from typing import List, Dict, Any, Optional

from kitt.index.schema import INDEX_SCHEMA_SQL, setup_fts5_tables
from kitt.index.scanner import RepositoryScanner
from kitt.index.graph import RepositoryGraph
from kitt.index.parser_registry import ParserRegistry
from kitt.security.workspace_fs import WorkspaceFileData, WorkspaceFileSystem

INDEX_SCHEMA_VERSION = "3"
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
                self._set_meta_locked("schema_version", INDEX_SCHEMA_VERSION)
                self._set_meta_locked("parser_registry_version", self.parser_registry.version)
                self._conn.execute("INSERT OR IGNORE INTO index_meta (key, value) VALUES ('index_generation', '0')")
                self._conn.execute("INSERT OR IGNORE INTO index_meta (key, value) VALUES ('state', 'EMPTY')")
                self._set_meta_locked("workspace_identity", hashlib.sha256(str(self.root_path).encode("utf-8")).hexdigest()[:16])
                self._set_meta_locked("capabilities", json.dumps(self._capabilities(), sort_keys=True))
                self._ensure_fts_consistency_locked()
                self._restore_graph_locked()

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

    def _build_or_update(self) -> Dict[str, int]:
        """Reconcile using short transactions without locking file I/O or parsers."""
        scanner = RepositoryScanner(self.root_path)
        files = scanner.scan_relative_files(
            max_files=self.max_files,
            max_file_bytes=self.max_file_bytes,
            max_total_bytes=self.max_total_bytes,
            should_stop=self._stop_event.is_set,
        )
        if self._stop_event.is_set():
            return self.ready_stats()
        modules_found = scanner.detect_modules(should_stop=self._stop_event.is_set)
        if self._stop_event.is_set():
            return self.ready_stats()

        scan_started = time.time()
        updated_count = 0
        seen_paths: set[str] = set()
        with self._lock, self._conn:
            self._index_modules_locked(modules_found)
            modules = self._module_rows_locked()
            self._set_meta_locked("state", "BOOTSTRAP")

        for rel_path in files:
            if self._stop_event.is_set():
                break
            path = self.root_path / rel_path
            try:
                stat = self.workspace_fs.stat_regular(rel_path)
            except (FileNotFoundError, IsADirectoryError, PermissionError, ValueError, OSError):
                continue
            seen_paths.add(rel_path)
            with self._lock:
                row = self._conn.execute(
                    "SELECT file_id, mtime_ns, size_bytes, content_hash, parser_version "
                    "FROM files WHERE path=?", (rel_path,)
                ).fetchone()
            adapter_version = self.parser_registry.adapter_for(path).version
            if (row and row["mtime_ns"] == stat.mtime_ns
                    and row["size_bytes"] == stat.size
                    and row["parser_version"] == adapter_version):
                continue
            try:
                file_data = self.workspace_fs.read(rel_path, max_bytes=self.max_file_bytes)
            except (FileNotFoundError, IsADirectoryError, PermissionError, ValueError, OSError):
                continue
            if (row and row["size_bytes"] == file_data.size
                    and row["content_hash"] == file_data.sha256
                    and row["parser_version"] == adapter_version):
                with self._lock, self._conn:
                    self._conn.execute(
                        "UPDATE files SET mtime_ns=?, indexed_at=? "
                        "WHERE file_id=? AND content_hash=?",
                        (file_data.mtime_ns, str(time.time()), row["file_id"], file_data.sha256),
                    )
                continue

            # CPU-intensive parsers must not block interactive SQLite queries.
            tags = self.parser_registry.parse(
                path, rel_path, content=file_data.content.decode("utf-8", errors="ignore")
            )
            if self._stop_event.is_set():
                break
            try:
                current_stat = self.workspace_fs.stat_regular(rel_path)
            except (FileNotFoundError, IsADirectoryError, PermissionError, ValueError, OSError):
                continue
            if (current_stat.mtime_ns != file_data.mtime_ns
                    or current_stat.size != file_data.size):
                continue
            with self._lock, self._conn:
                self._index_file_locked(
                    path, rel_path, modules, file_data=file_data,
                    parsed_tags=tags, reuse_parsed=True,
                )
                updated_count += 1

        if self._stop_event.is_set():
            with self._lock:
                return self._build_stats_locked(len(seen_paths), updated_count, 0)

        with self._lock, self._conn:
            # Do not remove files updated by another thread after the scan started.
            scan_complete = len(files) < self.max_files
            if scan_complete:
                indexed = self._conn.execute(
                    "SELECT file_id, path, indexed_at FROM files"
                ).fetchall()
                stale = [
                    row for row in indexed
                    if row["path"] not in seen_paths
                    and float(row["indexed_at"]) < scan_started
                ]
            else:
                stale = []
            for row in stale:
                self._delete_file_locked(row["file_id"])
            if updated_count or stale:
                self._rebuild_reference_edges_locked()
                self._conn.execute(
                    "UPDATE index_meta SET value=CAST(CAST(value AS INTEGER) + 1 AS TEXT) "
                    "WHERE key='index_generation'"
                )
            state = "READY" if scan_complete else "PARTIAL"
            self._set_meta_locked("state", state)
            self._set_meta_locked(
                "partial_reason",
                "" if scan_complete else f"file limit reached ({self.max_files})",
            )
            self._set_meta_locked("last_scan_at", str(time.time()))
            generation = int(self._conn.execute(
                "SELECT value FROM index_meta WHERE key='index_generation'"
            ).fetchone()["value"])
            meta = self.metadata()
        return {
            "scanned": len(files),
            "updated": updated_count,
            "deleted": len(stale),
            "generation": generation,
            "state": meta["state"],
            "freshness": meta.get("last_scan_at", ""),
            "partial_reason": meta.get("partial_reason", ""),
            "schema_version": meta.get("schema_version", ""),
        }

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

    def _file_hash(self, path: Path) -> str:
        rel_path = str(path.relative_to(self.root_path))
        return self.workspace_fs.read(
            rel_path, max_bytes=self.max_file_bytes
        ).sha256

    def bootstrap_then_background(self, paths: List[str] | None = None) -> Dict[str, int]:
        """Index explicit/recent paths now and schedule full indexing in background."""
        paths = list(dict.fromkeys(paths or []))
        stats = self.update_paths(paths) if paths else self._mark_bootstrap_partial("background index scheduled")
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

    def update_paths(self, paths: List[str]) -> Dict[str, int]:
        """Synchronously update known changed files without scanning the whole repository."""
        updated = deleted = 0
        impacted_source_ids: set[int] = set()
        changed_target_names: set[str] = set()
        graph_paths: set[str] = set()
        with self._lock, self._conn:
            modules = self._module_rows_locked()
            for raw_rel_path in dict.fromkeys(path for path in paths if path and not os.path.isabs(path)):
                try:
                    rel_path = self.workspace_fs.relative(raw_rel_path)
                    if rel_path == ".":
                        continue
                except PermissionError:
                    continue
                graph_paths.add(rel_path)
                row = self._conn.execute(
                    "SELECT file_id, mtime_ns, size_bytes, content_hash, parser_version FROM files WHERE path=?",
                    (rel_path,),
                ).fetchone()

                def remember_existing_symbols() -> None:
                    if not row:
                        return
                    impacted_source_ids.add(int(row["file_id"]))
                    symbol_rows = self._conn.execute(
                        "SELECT name, qualified_name FROM symbols WHERE file_id=?",
                        (row["file_id"],),
                    ).fetchall()
                    for symbol_row in symbol_rows:
                        changed_target_names.add(str(symbol_row["name"]))
                        if symbol_row["qualified_name"]:
                            changed_target_names.add(str(symbol_row["qualified_name"]))
                try:
                    file_stat = self.workspace_fs.stat_regular(rel_path)
                except (FileNotFoundError, IsADirectoryError, PermissionError, ValueError, OSError):
                    if row:
                        remember_existing_symbols()
                        self._delete_file_locked(row["file_id"])
                        deleted += 1
                    continue
                adapter_version = self.parser_registry.adapter_for(self.root_path / rel_path).version
                if (
                    row
                    and row["mtime_ns"] == file_stat.mtime_ns
                    and row["size_bytes"] == file_stat.size
                    and row["parser_version"] == adapter_version
                ):
                    # Explicit/working-set paths are checked on most turns.
                    # Avoid reading and hashing the entire file when secure
                    # metadata proves the indexed version is still current.
                    continue
                try:
                    file_data = self.workspace_fs.read(
                        rel_path, max_bytes=self.max_file_bytes
                    )
                except (FileNotFoundError, IsADirectoryError, PermissionError, ValueError, OSError):
                    if row:
                        remember_existing_symbols()
                        self._delete_file_locked(row["file_id"])
                        deleted += 1
                    continue
                if (
                    row
                    and row["size_bytes"] == file_data.size
                    and file_data.sha256 == row["content_hash"]
                    and row["parser_version"] == adapter_version
                ):
                    self._conn.execute(
                        "UPDATE files SET mtime_ns=?, indexed_at=? WHERE file_id=?",
                        (file_data.mtime_ns, str(time.time()), row["file_id"]),
                    )
                    continue
                remember_existing_symbols()
                self._index_file_locked(
                    self.root_path / rel_path, rel_path, modules, file_data=file_data
                )
                indexed_row = self._conn.execute(
                    "SELECT file_id FROM files WHERE path=?",
                    (rel_path,),
                ).fetchone()
                if indexed_row:
                    indexed_file_id = int(indexed_row["file_id"])
                    impacted_source_ids.add(indexed_file_id)
                    for symbol_row in self._conn.execute(
                        "SELECT name, qualified_name FROM symbols WHERE file_id=?",
                        (indexed_file_id,),
                    ).fetchall():
                        changed_target_names.add(str(symbol_row["name"]))
                        if symbol_row["qualified_name"]:
                            changed_target_names.add(str(symbol_row["qualified_name"]))
                updated += 1
            if updated or deleted:
                if changed_target_names:
                    names = sorted(changed_target_names)
                    placeholders = ",".join("?" for _ in names)
                    ref_rows = self._conn.execute(
                        f"SELECT DISTINCT file_id FROM refs WHERE target_name IN ({placeholders})",
                        tuple(names),
                    ).fetchall()
                    impacted_source_ids.update(int(ref_row["file_id"]) for ref_row in ref_rows)
                self._refresh_reference_edges_for_sources_locked(impacted_source_ids, graph_paths)
                self._conn.execute(
                    "UPDATE index_meta SET value=CAST(CAST(value AS INTEGER) + 1 AS TEXT) WHERE key='index_generation'"
                )
                curr_row = self._conn.execute("SELECT value FROM index_meta WHERE key='state'").fetchone()
                curr_state = curr_row["value"] if curr_row else "BOOTSTRAP"
                if curr_state == "READY":
                    self._set_meta_locked("state", "READY")
                    self._set_meta_locked("partial_reason", "")
                self._set_meta_locked("last_scan_at", str(time.time()))
            generation = int(self._conn.execute("SELECT value FROM index_meta WHERE key='index_generation'").fetchone()["value"])
            meta = self.metadata()
        return {
            "scanned": len(paths),
            "updated": updated,
            "deleted": deleted,
            "generation": generation,
            "state": meta["state"],
            "freshness": meta.get("last_scan_at", ""),
            "partial_reason": meta.get("partial_reason", ""),
            "schema_version": meta.get("schema_version", ""),
        }

    def _index_modules(self, modules: List[Dict[str, str]]) -> None:
        with self._lock, self._conn:
            self._index_modules_locked(modules)

    def _index_modules_locked(self, modules: List[Dict[str, str]]) -> None:
        for module in modules:
            manifest = module.get("manifest_path")
            digest = ""
            if manifest:
                try:
                    digest = self.workspace_fs.read(
                        manifest, max_bytes=self.max_file_bytes
                    ).sha256
                except (FileNotFoundError, IsADirectoryError, PermissionError, ValueError, OSError):
                    digest = ""
            self._conn.execute(
                """
                INSERT INTO modules (root_path, kind, manifest_path, content_hash)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(root_path) DO UPDATE SET
                    kind=excluded.kind,
                    manifest_path=excluded.manifest_path,
                    content_hash=excluded.content_hash
                """,
                (module["root_path"], module["kind"], manifest, digest),
            )

    def _module_rows(self) -> List[sqlite3.Row]:
        with self._lock:
            return self._module_rows_locked()

    def _module_rows_locked(self) -> List[sqlite3.Row]:
        return self._conn.execute("SELECT module_id, root_path FROM modules ORDER BY length(root_path) DESC").fetchall()

    def _index_file_locked(
        self,
        path: Path,
        rel_path: str,
        modules: List[sqlite3.Row],
        *,
        file_data: WorkspaceFileData | None = None,
        parsed_tags: Any = None,
        reuse_parsed: bool = False,
    ) -> None:
        file_data = file_data or self.workspace_fs.read(
            rel_path, max_bytes=self.max_file_bytes
        )
        content = file_data.content.decode("utf-8", errors="ignore")
        content_hash = file_data.sha256
        module_id = self._module_id_for_path(rel_path, modules)
        self._conn.execute(
            """
            INSERT INTO files (path, module_id, language, size_bytes, mtime_ns, content_hash, parser_version, indexed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                module_id=excluded.module_id,
                mtime_ns=excluded.mtime_ns,
                size_bytes=excluded.size_bytes,
                content_hash=excluded.content_hash,
                parser_version=excluded.parser_version,
                indexed_at=excluded.indexed_at
            """,
            (
                rel_path,
                module_id,
                path.suffix.lstrip("."),
                file_data.size,
                file_data.mtime_ns,
                content_hash,
                self.parser_registry.adapter_for(path).version,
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

        tags = parsed_tags if reuse_parsed else self.parser_registry.parse(path, rel_path, content=content)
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
        for start in range(0, len(lines), 200):
            chunk_content = "\n".join(lines[start:start + 200])
            chunk_hash = hashlib.sha256(chunk_content.encode("utf-8")).hexdigest()
            end_line = start + len(lines[start:start + 200])
            cur = self._conn.execute(
                "INSERT INTO chunks (file_id, start_line, end_line, content, content_hash) VALUES (?, ?, ?, ?, ?)",
                (file_id, start + 1, end_line, chunk_content, chunk_hash),
            )
            chunk_id = cur.lastrowid
            if self.has_fts5:
                self._conn.execute(
                    "INSERT INTO fts_chunks(rowid, chunk_id, file_id, path, symbol_name, content) VALUES (?, ?, ?, ?, ?, ?)",
                    (chunk_id, chunk_id, file_id, rel_path, " ".join(symbol_names), chunk_content),
                )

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
        ).fetchall()
        for row in rows:
            graph.add_edge(
                row["source_path"], row["target_path"], row["weight"], row["kind"]
            )
        self.graph = graph

    def _rebuild_reference_edges(self) -> None:
        with self._lock, self._conn:
            self._rebuild_reference_edges_locked()

    def _refresh_reference_edges_for_sources_locked(
        self,
        source_file_ids: set[int],
        graph_paths: set[str],
    ) -> None:
        """Recompute outgoing SQL and in-memory adjacencies for impacted sources."""
        if not source_file_ids:
            self._restore_graph_locked()
            return
        ids = sorted(source_file_ids)
        placeholders = ",".join("?" for _ in ids)
        self._conn.execute(
            f"DELETE FROM edges WHERE source_file_id IN ({placeholders})",
            tuple(ids),
        )
        rows = self._conn.execute(
            f"""
            SELECT r.file_id AS source_file_id, s.file_id AS target_file_id, r.kind
            FROM refs r
            JOIN symbols s
              ON s.name = r.target_name OR s.qualified_name = r.target_name
            WHERE r.file_id IN ({placeholders})
              AND r.file_id != s.file_id
            """,
            tuple(ids),
        ).fetchall()
        self._conn.executemany(
            """
            INSERT INTO edges (source_file_id, target_file_id, kind, weight)
            VALUES (?, ?, ?, 1.0)
            ON CONFLICT(source_file_id, target_file_id, kind) DO UPDATE SET
                weight=excluded.weight
            """,
            [
                (row["source_file_id"], row["target_file_id"], row["kind"])
                for row in rows
            ],
        )
        # Refresh only the changed source paths in the in-memory graph. Paths of
        # deleted files come from the caller; their IDs no longer exist in SQLite.
        affected_paths = set(graph_paths)
        path_rows = self._conn.execute(
            f"SELECT path FROM files WHERE file_id IN ({placeholders})", tuple(ids)
        ).fetchall()
        affected_paths.update(str(row["path"]) for row in path_rows)
        for path in affected_paths:
            self.graph.remove_outgoing(path)
        edges = self._conn.execute(
            f"""
            SELECT sf.path AS source_path, tf.path AS target_path, e.weight
            FROM edges e
            JOIN files sf ON sf.file_id=e.source_file_id
            JOIN files tf ON tf.file_id=e.target_file_id
            WHERE e.source_file_id IN ({placeholders})
            """, tuple(ids)
        ).fetchall()
        for edge in edges:
            self.graph.add_edge(edge["source_path"], edge["target_path"], edge["weight"])

    def _rebuild_reference_edges_locked(self) -> None:
        self._conn.execute("DELETE FROM edges")
        self.graph = RepositoryGraph()
        rows = self._conn.execute(
            """
            SELECT rf.file_id AS source_file_id, sf.file_id AS target_file_id, r.kind
            FROM refs r
            JOIN files rf ON rf.file_id = r.file_id
            JOIN symbols s ON s.name = r.target_name OR s.qualified_name = r.target_name
            JOIN files sf ON sf.file_id = s.file_id
            WHERE rf.file_id != sf.file_id
            """
        ).fetchall()
        self._conn.executemany(
            """
            INSERT INTO edges (source_file_id, target_file_id, kind, weight)
            VALUES (?, ?, ?, 1.0)
            ON CONFLICT(source_file_id, target_file_id, kind) DO UPDATE SET
                weight=excluded.weight
            """,
            [(row["source_file_id"], row["target_file_id"], row["kind"]) for row in rows],
        )
        path_edges = self._conn.execute(
            """
            SELECT sf.path AS source_path, tf.path AS target_path, e.weight
            FROM edges e
            JOIN files sf ON sf.file_id = e.source_file_id
            JOIN files tf ON tf.file_id = e.target_file_id
            """
        ).fetchall()
        for row in path_edges:
            self.graph.add_edge(row["source_path"], row["target_path"], row["weight"])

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
