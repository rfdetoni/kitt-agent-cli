from __future__ import annotations

from types import SimpleNamespace
from kitt.context.reconcile import _previous_snapshot
from kitt.evidence.ledger import EventLedger
from kitt.history.database import HistoryDatabase
from kitt.history.migrations import MigrationRunner
from kitt.history.repository import HistoryRepository


def test_snapshot_reads_only_latest_typed_event():
    calls = []

    class Ledger:
        def latest_event(self, conversation, kind):
            calls.append((conversation, kind))
            return SimpleNamespace(payload={"epoch": "previous"})

        def events(self, *args, **kwargs):
            raise AssertionError("reconciliation must not replay the event history")

    assert _previous_snapshot(Ledger(), "conversation") == {"epoch": "previous"}
    assert calls == [("conversation", "ContextEnvelopeSnapshot")]


def test_snapshot_query_uses_index_in_new_and_existing_schema():
    db = HistoryDatabase(in_memory=True)
    try:
        with db.get_connection() as connection:
            for existing in (False, True):
                if existing:
                    connection.execute("DROP INDEX idx_session_events_type_sequence")
                    MigrationRunner().migrate(connection)
                plan = connection.execute(
                    "EXPLAIN QUERY PLAN SELECT * FROM session_events "
                    "WHERE conversation_id=? AND event_type=? ORDER BY sequence DESC LIMIT 1",
                    ("conversation", "ContextEnvelopeSnapshot"),
                ).fetchall()
                assert any("idx_session_events_type_sequence" in row[3] for row in plan)
                assert not any("TEMP B-TREE" in row[3] for row in plan)
    finally:
        db.close()


def test_latest_snapshot_remains_visible_beyond_history_page_limit():
    db = HistoryDatabase(in_memory=True)
    try:
        repo = HistoryRepository(db)
        workspace = repo.get_or_create_workspace("/tmp/snapshot-regression")
        conversation = repo.create_conversation(workspace["id"], "snapshot")["id"]
        ledger = EventLedger(db)
        ledger.append_event(conversation, "ContextEnvelopeSnapshot", {"epoch": "old"})
        with db.get_connection() as connection:
            connection.executemany(
                "INSERT INTO session_events(id,conversation_id,sequence,event_type,"
                "payload_json,payload_hash,created_at) VALUES(?,?,?,?,?,?,?)",
                [(f"bulk-{n}", conversation, n + 2, "Other", "{}", "hash", 0)
                 for n in range(10000)],
            )
        ledger.append_event(conversation, "ContextEnvelopeSnapshot", {"epoch": "latest"})
        assert _previous_snapshot(ledger, conversation) == {"epoch": "latest"}
    finally:
        db.close()
