"""Reject unsupported SQLite before creating or modifying persistent state."""

import sqlite3

import pytest

from kitt.history.database import HistoryDatabase


def test_unsupported_sqlite_does_not_create_state(tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 34, 0))
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.34.0")
    root = tmp_path / "not-created"
    with pytest.raises(RuntimeError, match=r"requires SQLite >= 3\.35\.0"):
        HistoryDatabase(root)
    assert not root.exists()


def test_newer_sqlite_is_allowed_and_existing_state_survives_rejection(tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (4, 0, 0))
    db = HistoryDatabase(tmp_path)
    path = db.db_path
    db.close()
    before = path.read_bytes()
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 34, 0))
    with pytest.raises(RuntimeError, match="Upgrade Python's SQLite runtime"):
        HistoryDatabase(tmp_path)
    assert path.read_bytes() == before
