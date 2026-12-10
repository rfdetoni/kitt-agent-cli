import pytest

from kitt.artifacts.store import ArtifactStore
from kitt.harness.refiner import HarnessRefiner
from kitt.harness.repository import HarnessRepository
from kitt.learn.service import LearnService
from tests.test_event_ledger_replay import _ledger


def test_offline_probe_composes_only_verified_cheaper_revision_and_undoes(tmp_path):
    db, _, conversation = _ledger(tmp_path)
    with db.get_connection() as conn:
        workspace = conn.execute("SELECT workspace_id FROM conversations WHERE id=?", (conversation,)).fetchone()[0]
    repo = HarnessRepository(db)
    original = repo.add("SKILL", "WORKSPACE", "answer", "Be concise. " * 100, "user", workspace)
    calls = []

    class Client:
        def chat(self, messages, **kwargs):
            calls.append((messages, kwargs))
            return "42"

    try:
        service = LearnService(tmp_path, db, workspace)
        result = service.probe(Client(), ArtifactStore(str(tmp_path), db),
            {"name": "answer", "task": "Return 42", "expected": "42", "candidate": "Be concise.", "recursion_budget": 0})
        assert result["state"] == "OUTCOME_SUPPORTED"
        assert len(calls) == result["model_calls"] == 2
        assert all(kwargs["route"] == "learn" and kwargs["loop_action_budget"] == 0 for _, kwargs in calls)
        assert result["arms"][1]["input_tokens"] < result["arms"][0]["input_tokens"]
        assert any(entry.content == "Be concise." for entry in repo.active(workspace, None))
        HarnessRefiner(repo).rollback(result["refinement_id"], workspace_id=workspace)
        assert any(entry.id == original.id for entry in repo.active(workspace, None))
    finally:
        db.close()


def test_invalid_outcome_never_changes_skill_and_recursion_is_rejected(tmp_path):
    db, _, conversation = _ledger(tmp_path)
    with db.get_connection() as conn:
        workspace = conn.execute("SELECT workspace_id FROM conversations WHERE id=?", (conversation,)).fetchone()[0]
    repo = HarnessRepository(db)
    original = repo.add("SKILL", "WORKSPACE", "answer", "Long guidance. " * 100, "user", workspace)
    service = LearnService(tmp_path, db, workspace)
    manifest = {"name": "answer", "task": "Return 42", "expected": "42", "candidate": "short", "recursion_budget": 0}

    class Client:
        def chat(self, *args, **kwargs):
            with pytest.raises(RuntimeError, match="recursion"):
                service.probe(self, ArtifactStore(str(tmp_path), db), manifest)
            return "wrong"

    try:
        result = service.probe(Client(), ArtifactStore(str(tmp_path), db), manifest)
        assert result["state"] == "UNOBSERVED" and result["refinement_id"] is None
        assert any(entry.id == original.id for entry in repo.active(workspace, None))
        with pytest.raises(ValueError):
            service.probe(Client(), None, {**manifest, "recursion_budget": 1})
        with pytest.raises(ValueError):
            service.probe(Client(), None, {**manifest, "recursion_budget": False})

        class RetryingClient:
            def chat(self, *args, **kwargs):
                kwargs["attempt_callback"](0)
                kwargs["attempt_callback"](1)
                pytest.fail("Retry must be refused before a second transport attempt")

        with pytest.raises(RuntimeError, match="retry budget"):
            service.probe(RetryingClient(), ArtifactStore(str(tmp_path), db), manifest)
        assert not service._probe_lock.locked()
    finally:
        db.close()
