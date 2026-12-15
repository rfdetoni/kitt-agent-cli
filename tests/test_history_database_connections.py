from __future__ import annotations

import sqlite3
import threading

import pytest

from kitt.history.database import HistoryDatabase


def test_file_connection_is_reused_per_thread(tmp_path):
    db = HistoryDatabase(str(tmp_path))
    try:
        with db.get_connection() as first:
            first.execute("CREATE TABLE probe (value INTEGER)")
        with db.get_connection() as second:
            assert second is first
            second.execute("INSERT INTO probe VALUES (1)")
        with db.get_connection() as third:
            assert third.execute("SELECT value FROM probe").fetchone()[0] == 1
    finally:
        db.close()


def test_nested_blocks_join_outer_transaction_and_poison_on_error(tmp_path):
    db = HistoryDatabase(str(tmp_path))
    try:
        with db.get_connection() as conn:
            conn.execute("CREATE TABLE probe (value INTEGER)")
        with pytest.raises(RuntimeError):
            with db.get_connection() as outer:
                outer.execute("INSERT INTO probe VALUES (1)")
                try:
                    with db.get_connection() as inner:
                        assert inner is outer
                        inner.execute("INSERT INTO probe VALUES (2)")
                        raise RuntimeError("inner failure")
                except RuntimeError:
                    pass
                raise RuntimeError("outer failure")
        with db.get_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM probe").fetchone()[0] == 0
    finally:
        db.close()


def test_close_reopens_a_fresh_connection(tmp_path):
    db = HistoryDatabase(str(tmp_path))
    with db.get_connection() as conn:
        conn.execute("CREATE TABLE probe (value INTEGER)")
        conn.execute("INSERT INTO probe VALUES (7)")
    db.close()
    try:
        with db.get_connection() as reopened:
            assert reopened is not conn
            assert reopened.execute("SELECT value FROM probe").fetchone()[0] == 7
    finally:
        db.close()


def test_each_thread_gets_its_own_connection(tmp_path):
    db = HistoryDatabase(str(tmp_path))
    seen: dict[str, sqlite3.Connection] = {}

    def grab(name: str) -> None:
        with db.get_connection() as conn:
            seen[name] = conn

    try:
        with db.get_connection() as main_conn:
            seen["main"] = main_conn
        threads = [threading.Thread(target=grab, args=(name,)) for name in ("a", "b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert seen["a"] is not seen["main"]
        assert seen["b"] is not seen["main"]
        assert seen["a"] is not seen["b"]
    finally:
        db.close()


def test_close_does_not_close_connection_in_use_by_live_thread(tmp_path):
    db = HistoryDatabase(str(tmp_path))
    entered = threading.Event()
    release = threading.Event()
    outcome: dict[str, object] = {}

    def hold() -> None:
        with db.get_connection() as conn:
            outcome["held"] = conn
            entered.set()
            assert release.wait(timeout=10)
            conn.execute("CREATE TABLE probe (value INTEGER)")
            conn.execute("INSERT INTO probe VALUES (3)")
        with db.get_connection() as conn:
            outcome["recreated"] = conn
            outcome["value"] = conn.execute("SELECT value FROM probe").fetchone()[0]

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert entered.wait(timeout=10)
        db.close()
    finally:
        release.set()
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert outcome["value"] == 3
    assert outcome["recreated"] is not outcome["held"]
    db.close()
