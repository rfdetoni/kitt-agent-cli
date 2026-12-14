import json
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


def test_automatic_scheduling_failure_is_visible_without_leaking_context(tmp_path, monkeypatch, caplog):
    from kitt.composition.turn import build_turn_processor
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_events import TurnCompleted
    from kitt.domain.entities import ModelProfile
    from kitt.history.service import HistoryService

    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    monkeypatch.delenv("KITT_SEMANTIC_LOCAL_MODEL", raising=False)
    history = HistoryService(str(tmp_path))
    conversation = history.new_conversation()["id"]
    for _ in range(34):
        history.tree.append_entry(conversation, "MESSAGE", {"content": "noise " * 1000})
    head = history.tree.get_active_entry(conversation)
    calls = []
    class UnavailableMaintenance:
        def request_compaction(self, conversation, **kwargs):
            calls.append(conversation)
            raise RuntimeError("PRIVATE_MAINTENANCE_CONTEXT")
    class Client:
        profile = ModelProfile(backend="local", protocol="openai-compatible", model="fixture")
        def chat_stream(self, messages, **kwargs):
            yield "done"
    client = Client()
    processor = build_turn_processor(str(tmp_path), context_client=client, execution_client=client,
        history_service=history, compaction_service=UnavailableMaintenance(),
        config=RuntimeConfig(persistence_enabled=False, semantic_mode="local"))
    try:
        with caplog.at_level("WARNING"):
            events = list(processor.run_turn(TurnCommand(conversation, "Say done.")))
        assert isinstance(events[-1], TurnCompleted), events[-1]
        assert calls == [conversation]
        assert history.tree.get_active_entry(conversation) == head
        assert "Automatic history compaction scheduling failed (RuntimeError)" in caplog.text
        assert "PRIVATE_MAINTENANCE_CONTEXT" not in caplog.text
    finally:
        processor.close()
        history.close()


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


def test_incremental_folds_preserve_prefix_and_recover_exact_tiers(tmp_path):
    db, ledger, conv, tree = _history(tmp_path)
    service = CompactionService(db, tree, event_ledger=ledger)
    try:
        first = service.compact(conv, keep_recent=2)
        prefix = tree.get_active_path(conv)[:3]
        for index in range(20):
            tree.append_entry(conv, "TOOL_RESULT", {"content": f"batch {index} " + "noise " * 300})
        second = service.compact(conv, keep_recent=2)
        assert first and second
        assert tree.get_active_path(conv)[:3] == prefix
        assert first.entry_id not in tree.get_entry(second.entry_id).payload["compacted_entry_ids"]
        assert all(e.entry_type == "TOOL_RESULT" or e.entry_type == "MESSAGE" for e in service.recover(conv, second.entry_id))
        assert tree.get_entry(first.entry_id).payload["tier"] == 1
        # With no fresh growth, only summaries can justify a hierarchy fold.
        folded = service.compact(conv, keep_recent=2)
        assert folded
        assert tree.get_entry(folded.entry_id).payload["tier"] == 2
        assert [e.id for e in service.recover(conv, folded.entry_id)] == [first.entry_id, second.entry_id]
        assert service.recover(conv, first.entry_id)[0].payload["content"].startswith("Read src/file2.py")
        assert service.compact(conv, keep_recent=2) is None
        other = "another-conversation"
        with pytest.raises(ValueError, match="does not belong"):
            service.recover(other, first.entry_id)
    finally:
        service.close()
        db.close()


def test_compaction_does_not_split_live_turn(tmp_path):
    db, ledger, conv, tree = _history(tmp_path)
    service = CompactionService(db, tree)
    try:
        for index in range(8):
            tree.append_entry(conv, "TOOL_RESULT", {"content": f"live {index}"}, turn_id="active-turn")
        live = tree.get_active_path(conv)[-8:]
        assert service.compact(conv, keep_recent=2)
        assert [e.payload for e in tree.get_active_path(conv)[-8:]] == [e.payload for e in live]
    finally:
        service.close()
        db.close()


def test_checkpoint_is_structured_exact_and_source_handle_reaches_context(tmp_path):
    from kitt.artifacts.store import ArtifactStore
    from kitt.history.context_builder import HistoryContextBuilder

    db, ledger, conv, tree = _history(tmp_path)
    with db.get_connection() as conn:
        workspace = conn.execute("SELECT workspace_id FROM conversations WHERE id=?", (conv,)).fetchone()[0]
    artifacts = ArtifactStore(str(tmp_path), db)
    service = CompactionService(db, tree, artifact_store=artifacts, workspace_id=workspace)
    before = tree.get_active_path(conv)
    try:
        result = service.compact(conv, keep_recent=2)
        assert result
        source = artifacts.get(result.recovery_refs[0]["artifact_id"])
        assert source.workspace_id == workspace and source.conversation_id == conv
        assert source.sensitivity == "PRIVATE"
        saved = json.loads(artifacts.read_text(source.id))
        assert [row["id"] for row in saved] == [entry.id for entry in before[2:-2]]
        assert saved[0]["payload"] == before[2].payload
        assert saved[0]["content_hash"] == before[2].content_hash
        assert source.id in HistoryContextBuilder(tree).build(conv, max_tokens=10000)
        assert [e.id for e in service.recover(conv, result.entry_id)] == [e.id for e in before[2:-2]]
    finally:
        service.close()
        db.close()
