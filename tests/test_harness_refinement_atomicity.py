"""A refinement and its entry mutations form one durable consistency boundary."""

from concurrent.futures import ThreadPoolExecutor
import sqlite3
from threading import Barrier

import pytest

from kitt.harness.refiner import HarnessRefiner
from kitt.harness.repository import HarnessRepository
from kitt.history.database import HistoryDatabase
from kitt.history.repository import HistoryRepository, resolve_workspace_identity


@pytest.fixture(params=[False, True], ids=["file", "memory"])
def context(tmp_path, request):
    db = HistoryDatabase(tmp_path, in_memory=request.param)
    try:
        workspace = resolve_workspace_identity(db, tmp_path)
        conversation = HistoryRepository(db).create_conversation(workspace.id)["id"]
        repo = HarnessRepository(db)
        yield (
            repo,
            HarnessRefiner(repo),
            {"workspace_id": workspace.id, "conversation_id": conversation},
        )
    finally:
        db.close()


def edit(name, *, target=None, action=None):
    return {
        "action": action or ("update" if target else "create"),
        "kind": "memory",
        "scope": "workspace",
        "name": name,
        "content": name,
        **({"id": target} if target else {}),
    }


def test_failed_apply_leaves_no_partial_rows_or_status(context):
    repo, refiner, scope = context
    original = repo.add("KNOWLEDGE", "WORKSPACE", "original", "old", "user", scope["workspace_id"])
    rid, _ = refiner.prepare(
        {"edits": [edit("updated", target=original.id), edit("fail")]}, **scope
    )
    with repo.db.get_connection() as conn:
        conn.execute("""CREATE TRIGGER fail_entry BEFORE INSERT ON harness_entries
                        WHEN NEW.name='fail' BEGIN SELECT RAISE(ABORT,'injected failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        refiner.apply(rid)
    assert repo.get(original.id).status == "ACTIVE"
    assert repo.refinement(rid).state == "PROPOSED"
    with repo.db.get_connection() as conn:
        assert conn.execute("SELECT count(*) FROM harness_entries").fetchone()[0] == 1


def test_failed_rollback_preserves_applied_entries(context):
    repo, refiner, scope = context
    rid, _ = refiner.prepare({"edits": [edit("created")]}, **scope)
    created = refiner.apply(rid)["created_ids"][0]
    with repo.db.get_connection() as conn:
        conn.execute("""CREATE TRIGGER fail_rollback BEFORE UPDATE ON harness_refinements
                        WHEN NEW.state='ROLLED_BACK'
                        BEGIN SELECT RAISE(ABORT,'injected failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        refiner.rollback(rid)
    assert repo.get(created).status == "ACTIVE"
    assert repo.refinement(rid).state == "APPLIED"


def test_stale_preview_and_rollback_do_not_overwrite_newer_refinement(context):
    repo, refiner, scope = context
    first, _ = refiner.prepare({"edits": [edit("first")]}, **scope)
    original = refiner.apply(first)["created_ids"][0]
    second, _ = refiner.prepare({"edits": [edit("second", target=original)]}, **scope)
    stale, _ = refiner.prepare({"edits": [edit("stale", target=original)]}, **scope)
    current = refiner.apply(second)["created_ids"][0]
    with pytest.raises(ValueError, match="out of scope|changed"):
        refiner.apply(stale)
    with pytest.raises(ValueError, match="changed"):
        refiner.rollback(first)
    assert repo.get(current).status == "ACTIVE"
    assert repo.get(original).status == "SUPERSEDED"
    assert refiner.rollback(second)
    assert refiner.rollback(first)


def test_concurrent_apply_has_exactly_one_winner(context):
    repo, refiner, scope = context
    rid, _ = refiner.prepare({"edits": [edit("once")]}, **scope)
    barrier = Barrier(2)

    def apply():
        barrier.wait(timeout=5)
        try:
            return bool(refiner.apply(rid))
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: apply(), range(2))) == [False, True]
    assert len(repo.active(**scope)) == 1


def test_create_cannot_smuggle_existing_target_and_global_entry_is_not_mutable(context):
    repo, refiner, scope = context
    global_entry = repo.add("KNOWLEDGE", "GLOBAL", "global", "shared", "user")
    with pytest.raises(ValueError, match="create"):
        refiner.prepare(
            {"edits": [edit("smuggled", target=global_entry.id, action="create")]}, **scope
        )
    with pytest.raises(PermissionError, match="inherited"):
        refiner.prepare({"edits": [edit("changed", target=global_entry.id)]}, **scope)
    assert repo.get(global_entry.id).status == "ACTIVE"


def test_duplicate_targets_and_sessionless_creation_are_rejected(context):
    repo, refiner, scope = context
    original = repo.add("KNOWLEDGE", "WORKSPACE", "original", "old", "user", scope["workspace_id"])
    with pytest.raises(ValueError, match="same entry"):
        refiner.prepare(
            {"edits": [edit("a", target=original.id), edit("b", target=original.id)]}, **scope
        )
    with pytest.raises(ValueError, match="conversation_id"):
        refiner.prepare(
            {"edits": [{**edit("a"), "scope": "session"}]},
            workspace_id=scope["workspace_id"],
            conversation_id=None,
        )
