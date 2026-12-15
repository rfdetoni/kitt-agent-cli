import os
import sqlite3
import threading
from pathlib import Path

from kitt.history.migrations import CURRENT_SCHEMA_STATEMENTS, CURRENT_SCHEMA_VERSION

SCHEMA_VERSION = CURRENT_SCHEMA_VERSION
CREATE_TABLES_SQL = "\n".join(CURRENT_SCHEMA_STATEMENTS)
MIN_SQLITE_VERSION = (3, 35, 0)


class _CachedConnectionContext:
    """Reuse one file connection per thread.

    Opening a connection and applying ``PRAGMA synchronous = NORMAL`` costs
    ~1 ms on this schema/filesystem, which dominated append-heavy paths
    (10k ledger events). The cached connection is created once per thread;
    nested ``get_connection()`` blocks in the same thread join the outer
    transaction, and only the outermost exit commits. An exception at any
    depth poisons the transaction so a suppressed inner failure cannot be
    committed by the outer block.
    """

    def __init__(self, owner: "HistoryDatabase"):
        self._owner = owner
        self._state: dict | None = None

    def __enter__(self) -> sqlite3.Connection:
        self._state = self._owner._thread_state()
        self._state["depth"] += 1
        return self._state["conn"]

    def __exit__(self, exc_type, exc_val, exc_tb):
        state = self._state if self._state is not None else self._owner._thread_state()
        if exc_type is not None:
            state["poisoned"] = True
        state["depth"] -= 1
        if state["depth"] <= 0:
            state["depth"] = 0
            try:
                if state["poisoned"]:
                    state["conn"].rollback()
                else:
                    state["conn"].commit()
            finally:
                state["poisoned"] = False
        return False

    def __getattr__(self, name):
        state = self._state if self._state is not None else self._owner._thread_state()
        return getattr(state["conn"], name)


class _InMemoryConnectionContext:
    """Serialize transactions for the shared in-memory SQLite connection."""

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock):
        self._conn = conn
        self._lock = lock

    def __enter__(self) -> sqlite3.Connection:
        self._lock.acquire()
        return self._conn

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type:
                try:
                    self._conn.rollback()
                except Exception:
                    pass
            else:
                self._conn.commit()
        finally:
            self._lock.release()
        return False

    def __getattr__(self, name):
        return getattr(self._conn, name)


class HistoryDatabase:
    """SQLite database manager for persistent workspace conversation history."""

    def __init__(self, root_dir: str = ".", in_memory: bool = False):
        if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
            raise RuntimeError(
                "KITT requires SQLite >= 3.35.0 for atomic RETURNING queries; "
                f"Python is linked to SQLite {sqlite3.sqlite_version}. "
                "Upgrade Python's SQLite runtime before opening agent state."
            )
        self.in_memory = in_memory or root_dir == ":memory:"
        self._mem_lock = threading.RLock()
        self._local = threading.local()
        self._conn_lock = threading.Lock()
        # thread ident -> (thread, pid, connection); only the owning thread
        # (or a thread that has already finished) may close a connection:
        # closing one another thread is using crashes inside libsqlite3.
        self._open_conns: dict[int, tuple[threading.Thread, int, sqlite3.Connection]] = {}
        self._generation = 0
        if self.in_memory:
            self.root_path = Path(".").resolve()
            self.db_path = ":memory:"
            self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._mem_conn.row_factory = sqlite3.Row
            self._mem_conn.execute("PRAGMA foreign_keys = ON;")
            self._init_memory_db()
        else:
            self.root_path = Path(root_dir).expanduser().resolve(strict=False)
            self.kitt_dir = self.root_path / ".kitt" / "history"
            self.kitt_dir.mkdir(parents=True, exist_ok=True)
            self.db_path = self.kitt_dir / "history.sqlite3"
            self._init_db()

    def _init_memory_db(self) -> None:
        from kitt.history.migrations import MigrationRunner

        with self._mem_lock:
            MigrationRunner().migrate(self._mem_conn)

    def _thread_state(self) -> dict:
        state = getattr(self._local, "state", None)
        if state is not None and state["depth"] > 0:
            # Never swap connections mid-transaction, even if close() ran
            # on another thread meanwhile.
            return state
        if (
            state is None
            or state["pid"] != os.getpid()
            or state["generation"] != self._generation
        ):
            if state is not None and state["pid"] == os.getpid():
                try:
                    state["conn"].close()
                except Exception:
                    pass
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=10.0,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.executescript(
                "PRAGMA foreign_keys = ON;"
                " PRAGMA busy_timeout = 5000;"
                " PRAGMA synchronous = NORMAL;"
            )
            with self._conn_lock:
                self._open_conns[threading.get_ident()] = (
                    threading.current_thread(),
                    os.getpid(),
                    conn,
                )
            state = {
                "conn": conn,
                "depth": 0,
                "poisoned": False,
                "pid": os.getpid(),
                "generation": self._generation,
            }
            self._local.state = state
        return state

    def get_connection(self):
        if self.in_memory:
            return _InMemoryConnectionContext(self._mem_conn, self._mem_lock)
        return _CachedConnectionContext(self)

    def _init_db(self) -> None:
        from kitt.history.migrations import MigrationRunner

        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            MigrationRunner().migrate(conn)
        finally:
            conn.close()

    def close(self) -> None:
        """Flush the WAL and close cached per-thread connections."""
        if self.in_memory:
            with self._mem_lock:
                try:
                    self._mem_conn.close()
                except Exception:
                    pass
            return
        try:
            with self.get_connection() as conn:
                conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
        except sqlite3.Error:
            pass
        with self._conn_lock:
            self._generation += 1
            # Close only this thread's connection and those whose owner
            # thread already finished. A live thread keeps its connection
            # until its next get_connection(), which recreates it under the
            # new generation; closing it here crashes inside libsqlite3.
            closable = [
                ident
                for ident, (thread, pid, _conn) in self._open_conns.items()
                if pid == os.getpid()
                and (ident == threading.get_ident() or not thread.is_alive())
            ]
            conns = [self._open_conns.pop(ident)[2] for ident in closable]
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
