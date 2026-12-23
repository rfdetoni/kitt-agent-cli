"""Controlled probes compare the same committed tree and retain strict receipts."""

import subprocess
from pathlib import Path

import pytest

from kitt.harness.experiments import HarnessExperimentService
from kitt.harness.evolution import HarnessEvolutionService
from kitt.harness.repository import HarnessRepository
from kitt.history.database import HistoryDatabase
from kitt.history.repository import resolve_workspace_identity
from kitt.native.coordinator import WorkspaceCoordinator


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def experiment(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.invalid")
    (root / "code").write_text("reference")
    git(root, "add", "code")
    git(root, "commit", "-m", "baseline")
    db = HistoryDatabase(tmp_path / "state")
    try:
        workspace = resolve_workspace_identity(db, root)
        coordinator = WorkspaceCoordinator(root, tmp_path / "state", db, workspace.id)
        evolution = HarnessEvolutionService(db, HarnessRepository(db))
        baseline = evolution.capture_snapshot(workspace.id, runtime_facts={"arm": "base"})
        candidate = evolution.capture_snapshot(workspace.id, runtime_facts={"arm": "candidate"})
        service = HarnessExperimentService(db, coordinator=coordinator)
        kwargs = dict(
            name="comparison", task={"inputs": ["same"]},
            baseline_snapshot_id=baseline["id"], candidate_snapshot_id=candidate["id"],
            primary_metric={"direction": "lower-is-better"},
            guardrail_metric={"direction": "higher-is-better"},
        )
        yield root, service, service.create(workspace.id, **kwargs)
    finally:
        db.close()


def receipt(value=1):
    return {"primary_value": value, "guardrail_value": 1,
            "validation_ok": True, "evidence_refs": ["gate:host"]}


def test_same_revision_and_task_even_if_head_changes(experiment):
    root, service, identity = experiment
    original = git(root, "rev-parse", "HEAD")
    paths = []

    def evaluate(arm, workspace, snapshot, task):
        paths.append(Path(workspace))
        assert git(workspace, "rev-parse", "HEAD") == original
        assert (Path(workspace) / "code").read_text() == "reference"
        assert task == {"inputs": ["same"]}
        task["inputs"].append("mutation")
        (Path(workspace) / "code").write_text(arm)
        if arm == "baseline":
            (root / "code").write_text("new HEAD")
            git(root, "commit", "-am", "advance")
        return receipt(2 if arm == "baseline" else 1)

    outcome = service.run(identity, evaluate)
    assert outcome["state"] == "CANDIDATE_BETTER"
    assert outcome["base_revision"] == original
    assert len(set(paths)) == 2 and not any(p.exists() for p in paths)
    assert (root / "code").read_text() == "new HEAD"
    with pytest.raises(ValueError, match="already"):
        service.run(identity, evaluate)


def test_dirty_workspace_never_executes(experiment):
    root, service, identity = experiment
    (root / "untracked").write_text("important")
    with pytest.raises(RuntimeError, match="clean committed"):
        service.run(identity, lambda *_: pytest.fail("must not execute"))
    assert service.get(identity)["state"] == "BLOCKED"


@pytest.mark.parametrize("key,value", [
    ("primary_value", float("nan")),
    ("guardrail_value", float("inf")),
    ("validation_ok", "yes"),
    ("evidence_refs", []),
])
def test_unverifiable_metrics_fail_closed(experiment, key, value):
    _, service, identity = experiment
    paths = []

    def evaluate(arm, workspace, snapshot, task):
        paths.append(Path(workspace))
        return {**receipt(), key: value}

    with pytest.raises(ValueError, match="experiment evaluator"):
        service.run(identity, evaluate)
    assert service.get(identity)["state"] == "BLOCKED"
    assert len(paths) == 1 and not paths[0].exists()


def test_experiment_snapshots_are_workspace_scoped(experiment, tmp_path):
    _, service, _ = experiment
    other = tmp_path / "other"
    other.mkdir()
    scope = resolve_workspace_identity(service.db, other)
    evolution = HarnessEvolutionService(service.db, HarnessRepository(service.db))
    local = evolution.capture_snapshot(service.coordinator.workspace_id,
                                       runtime_facts={"same": "payload"})
    foreign = evolution.capture_snapshot(scope.id, runtime_facts={"same": "payload"})
    assert local["snapshot_hash"] == foreign["snapshot_hash"]
    assert local["id"] != foreign["id"]
    metric = {"direction": "lower-is-better"}
    with pytest.raises(ValueError, match="belong"):
        service.create(service.coordinator.workspace_id, name="cross-scope",
                       task={"prompt": "x"}, baseline_snapshot_id=local["id"],
                       candidate_snapshot_id=foreign["id"], primary_metric=metric,
                       guardrail_metric=metric)
