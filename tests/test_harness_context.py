"""Harness context must respect scope, prompt budgets and resource ownership."""

from contextlib import contextmanager
import sqlite3

import pytest

from kitt.harness.refiner import HarnessRefiner
from kitt.harness.repository import HarnessRepository
from kitt.harness.models import HarnessEntry, render_harness_prompt
from kitt.harness.service import HarnessService
from kitt.history.database import HistoryDatabase
from kitt.history.repository import HistoryRepository, resolve_workspace_identity


@pytest.fixture
def harness(tmp_path):
    db = HistoryDatabase(in_memory=True)
    try:
        workspace = resolve_workspace_identity(db, tmp_path)
        other_workspace = resolve_workspace_identity(db, tmp_path / "other")
        history = HistoryRepository(db)
        conversation = history.create_conversation(workspace.id, "first")["id"]
        other_conversation = history.create_conversation(workspace.id, "second")["id"]
        repo = HarnessRepository(db)
        yield (
            repo,
            HarnessService(repo),
            workspace.id,
            other_workspace.id,
            conversation,
            other_conversation,
        )
    finally:
        db.close()


def seed_scopes(harness):
    repo, _, workspace, other_workspace, conversation, other_conversation = harness
    for name, scope, wid, cid in (
        ("global", "GLOBAL", None, None),
        ("workspace", "WORKSPACE", workspace, None),
        ("session", "SESSION", workspace, conversation),
        ("other-workspace", "WORKSPACE", other_workspace, None),
        ("other-session", "SESSION", workspace, other_conversation),
    ):
        repo.add("KNOWLEDGE", scope, name, name, "user", wid, cid)


@pytest.mark.parametrize(
    "scope,expected",
    [
        ("global", {"global"}),
        ("workspace", {"global", "workspace"}),
        ("session", {"global", "workspace", "session"}),
    ],
)
def test_missing_scope_never_broadens_visibility(harness, scope, expected):
    seed_scopes(harness)
    repo, _, workspace, _, conversation, _ = harness
    wid = workspace if scope != "global" else None
    cid = conversation if scope == "session" else None
    assert {entry.name for entry in repo.active(wid, cid)} == expected


def test_prompt_budget_includes_separators(harness):
    repo, service, workspace, _, _, _ = harness
    for name in ("a", "b"):
        repo.add("KNOWLEDGE", "WORKSPACE", name, "é", "user", workspace)
    both = service.prompt(workspace, max_chars=100000)
    first = both.split("\n\n")[0]
    assert "source=user" in first and "confidence=1.00" in first
    assert service.prompt(workspace, max_chars=len(both) - 1) == first
    assert service.prompt(workspace, max_chars=len(both)) == both
    assert service.prompt(workspace, max_chars=0) == ""


def test_negative_prompt_budget_is_rejected(harness):
    with pytest.raises(ValueError, match="max_chars"):
        harness[1].prompt(harness[2], max_chars=-1)


def test_renderer_is_pure_and_stops_at_first_nonfitting_entry():
    entry = HarnessEntry(
        id="h_test",
        entry_kind="KNOWLEDGE",
        scope="WORKSPACE",
        name="a",
        content="é",
        confidence=1,
        status="ACTIVE",
        version=1,
        content_hash="",
        created_at=0,
        created_by="user",
    )

    def entries():
        yield entry
        yield entry
        raise AssertionError("entries beyond the budget must not be consumed")

    expected = "[WORKSPACE/a source=user confidence=1.00 created=unknown version=1]\né"
    assert render_harness_prompt(entries(), len(expected)) == expected
    assert render_harness_prompt(entries(), len(expected) - 1) == ""
    assert render_harness_prompt(entries(), 0) == ""


def test_prompt_does_not_decode_rows_beyond_budget(harness):
    repo, service, workspace, _, _, _ = harness
    for name in ("a", "b", "c"):
        entry = repo.add("KNOWLEDGE", "WORKSPACE", name, "content", "user", workspace)
    with repo.db.get_connection() as conn:
        conn.execute("UPDATE harness_entries SET evidence_json='invalid' WHERE id=?", (entry.id,))
    from datetime import datetime, timezone

    today = datetime.now(timezone.utc).date().isoformat()
    expected = (
        f"[WORKSPACE/a source=user confidence=1.00 created={today} version=1]"
        "\ncontent"
    )
    assert service.prompt(workspace, max_chars=len(expected)) == expected


@pytest.mark.parametrize("invalid_evidence", [False, True])
def test_prompt_releases_file_connection_on_early_exit_or_error(
    tmp_path, monkeypatch, invalid_evidence
):
    db = HistoryDatabase(tmp_path)
    repo = HarnessRepository(db)
    service = HarnessService(repo)
    entry = repo.add("KNOWLEDGE", "GLOBAL", "a", "content", "user")
    if invalid_evidence:
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE harness_entries SET evidence_json='invalid' WHERE id=?", (entry.id,)
            )
    connections = []
    get_connection = db.get_connection

    @contextmanager
    def tracked_connection():
        with get_connection() as conn:
            connections.append(conn)
            yield conn

    monkeypatch.setattr(db, "get_connection", tracked_connection)
    try:
        if invalid_evidence:
            with pytest.raises(ValueError):
                service.prompt(max_chars=1)
        else:
            assert service.prompt(max_chars=1) == ""
        assert len(connections) == 1
        # File connections are cached per thread and intentionally stay
        # open; the contract is that no transaction/lock leaks past the
        # block, on early exit and on error alike.
        assert not connections[0].in_transaction
        probe = sqlite3.connect(str(db.db_path), timeout=1.0)
        try:
            probe.execute("BEGIN IMMEDIATE")
            probe.rollback()
        finally:
            probe.close()
    finally:
        db.close()


def test_empty_prompt_budget_does_not_access_storage(harness, monkeypatch):
    repo, service, workspace, _, _, _ = harness

    def unexpected_connection():
        raise AssertionError("empty budget must not access storage")

    monkeypatch.setattr(repo.db, "get_connection", unexpected_connection)
    assert service.prompt(workspace, max_chars=0) == ""


def test_refinement_without_session_cannot_target_session_entries(harness):
    repo, _, workspace, _, conversation, _ = harness
    target = repo.add("KNOWLEDGE", "SESSION", "private", "content", "user", workspace, conversation)
    with pytest.raises(ValueError, match="out of scope"):
        HarnessRefiner(repo).preview(
            {"edits": [{"action": "delete", "kind": "memory", "id": target.id}]},
            workspace_id=workspace,
            conversation_id=None,
        )


def test_inactive_and_foreign_entries_are_excluded(harness):
    repo, service, workspace, _, conversation, _ = harness
    seed_scopes(harness)
    for entry in repo.active(workspace, conversation):
        repo.set_status(entry.id, "DELETED")
    assert service.prompt(workspace, conversation) == ""
    assert repo.active("' OR 1=1 --", conversation) == []
