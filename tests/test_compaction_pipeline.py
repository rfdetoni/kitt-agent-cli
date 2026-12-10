from threading import Event

import pytest

from kitt.compaction.service import CompactionService
from kitt.domain.context_projection import compaction_reserve
from kitt.history.session_tree import SessionTreeRepository
from tests.test_event_ledger_replay import _ledger


def _history(tmp_path):
    db, ledger, conv = _ledger(tmp_path)
    tree = SessionTreeRepository(db)
    for index in range(40):
        tree.append_entry(conv, "MESSAGE", {"content": f"Read src/file{index}.py " + "noise " * 200})
    return db, ledger, conv, tree


def test_compaction_retains_first_recent_cumulative_files_and_event(tmp_path):
    db, ledger, conv, tree = _history(tmp_path)
    before = tree.get_active_path(conv)
    service = CompactionService(db, tree, event_ledger=ledger,
        summarizer=lambda _: pytest.fail("deterministic progress should avoid LLM"))
    try:
        result = service.compact(conv, keep_recent=2)
        assert result and result.tokens_after <= result.tokens_before * 0.9
        after = tree.get_active_path(conv)
        assert after[:2] == before[:2]
        assert [e.payload for e in after[-2:]] == [e.payload for e in before[-2:]]
        assert len(result.working_state.affected_artifacts) == 40
        assert tree.get_entry(before[10].id) is not None
        assert ledger.latest_event(conv, "ContextCondensed").payload["entry_id"] == result.entry_id
        for index in range(40, 50):
            tree.append_entry(conv, "MESSAGE", {"content": f"Read src/file{index}.py " + "noise " * 200})
        again = service.compact(conv, keep_recent=2)
        assert again and len(again.working_state.affected_artifacts) == 50
    finally:
        service.close()
        db.close()


def test_compaction_atomic_rollback_and_stale_work(tmp_path, monkeypatch):
    db, ledger, conv, tree = _history(tmp_path)
    service = CompactionService(db, tree, event_ledger=ledger)
    head = tree.get_active_entry(conv)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(ledger, "append", lambda *a, **k: (_ for _ in ()).throw(OSError("ledger full")))
            with pytest.raises(OSError, match="ledger full"):
                service.compact(conv, keep_recent=2)
        assert tree.get_active_entry(conv) == head
        with db.get_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM compactions").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM session_entries").fetchone()[0] == 40
        checkpoint = service._checkpoint
        def raced_checkpoint(**kwargs):
            tree.append_entry(conv, "MESSAGE", {"content": "concurrent user intent"})
            return checkpoint(**kwargs)
        monkeypatch.setattr(service, "_checkpoint", raced_checkpoint)
        assert service.compact(conv, keep_recent=2) is None
        assert tree.get_active_entry(conv).payload["content"] == "concurrent user intent"
    finally:
        service.close()
        db.close()


def test_background_compaction_is_bounded_and_has_explicit_shutdown(tmp_path, monkeypatch):
    db, ledger, conv = _ledger(tmp_path)
    service = CompactionService(db, SessionTreeRepository(db))
    started, release = Event(), Event()
    def blocking(*args):
        started.set()
        assert release.wait(5)
    monkeypatch.setattr(service, "compact", blocking)
    try:
        assert service.request_compaction(conv)
        assert started.wait(1)
        assert not service.request_compaction(conv)
        for index in range(7):
            assert service.request_compaction(f"queued-{index}")
        assert not service.request_compaction("queue-overflow")
    finally:
        release.set()
        service.close()
        assert not service.request_compaction(conv)
        db.close()


def test_small_compaction_must_make_ten_percent_progress(tmp_path):
    db, ledger, conv = _ledger(tmp_path)
    tree = SessionTreeRepository(db)
    for _ in range(6):
        tree.append_entry(conv, "MESSAGE", {"content": "tiny"})
    service = CompactionService(db, tree)
    head = tree.get_active_entry(conv)
    try:
        assert service.compact(conv, keep_recent=2) is None
        assert tree.get_active_entry(conv) == head
        assert compaction_reserve(8192) == 2048
        assert compaction_reserve(32768) == 8192
        assert compaction_reserve(65536) == 16384
    finally:
        service.close()
        db.close()
