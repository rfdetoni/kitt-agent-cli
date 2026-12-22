"""Test the opt-in dataset through its real CLI, history database and private filesystem."""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import closing
from pathlib import Path
from stat import S_IMODE

from kitt.goals.service import GoalService
from kitt.history.service import HistoryService
from kitt.interface.cli.main import main
from kitt.learn.verified_dataset import _digest


def _seed(store, *, label, evidence, succeeded=True):
    goals = GoalService(store.db)
    goal = goals.create_contract(store.new_conversation()["id"], "secret objective", [
        {"local_id": name, "kind": kind, "title": label, "prompt": "secret prompt",
         "validation_prompt": "secret validation", "success_criteria": []}
        for name, kind in (("TASK", "task"), ("FINAL", "final"))
    ])
    with store.db.get_connection() as conn:
        conn.execute("UPDATE goals SET state=? WHERE id=?", ("SUCCEEDED" if succeeded else "BLOCKED", goal.id))
        conn.execute(
            "UPDATE goal_contract_items SET status='DONE', evidence_json=? WHERE goal_id=?",
            (json.dumps(evidence), goal.id),
        )
    return goal.id


def _evidence(language, *, backend="bubblewrap"):
    return {
        "verification": {"success": True, "model": "secret model"},
        "changed_paths": [f"private/facility/sensitive-code.{language}"],
        "host_checks": {"ok": True, "steps": [
            {"name": "rust.tests", "kind": "test", "returncode": 0, "passed": True,
             "isolated_backend": backend, "evidence_state": "OUTCOME_SUPPORTED",
             "argv": ["secret command"], "output": "secret test output"},
        ]},
        "verified_rescue": {"diagnostic": "test_assertion", "hypothesis": "check_test_fixture"},
    }


def test_export_is_opt_in_workspaces_private_and_label_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    root = tmp_path / "project"
    root.mkdir()
    other = tmp_path / "different"
    other.mkdir()

    def blocked(*_args, **_kwargs):
        raise AssertionError("Dataset export must not contact providers or update servers")

    monkeypatch.setattr("kitt.update_check.start_update_check", blocked)
    monkeypatch.setattr("kitt.memory.shared_client.KittMemoryClient.ping", blocked)
    with closing(HistoryService(str(root))) as history:
        examples_by_split = {}
        for index in range(50):
            goal_id = _seed(history, label="secret item", evidence=_evidence("rs"))
            split = "test" if int(_digest("goal", goal_id)[:4], 16) < 13107 else "train"
            examples_by_split.setdefault(split, goal_id)
            if len(examples_by_split) == 2:
                break
        assert set(examples_by_split) == {"train", "test"}
        # Distinct train signature proves separation; duplicate signature
        # originally present on both sides is preserved only in test.
        with history.db.get_connection() as conn:
            conn.execute(
                "UPDATE goal_contract_items SET evidence_json=? WHERE goal_id=? AND kind='task'",
                (json.dumps(_evidence("java")), examples_by_split["train"]),
            )
        _seed(history, label="untrusted backend", evidence=_evidence("cs", backend="none"))
        _seed(history, label="incomplete", evidence=_evidence("ts"), succeeded=False)

    with closing(HistoryService(str(other))) as separate:
        _seed(separate, label="outside scope", evidence=_evidence("go"))

    args = ["learn", "export-dataset", "--root", str(root), "--limit", "500"]
    assert main(args) == 0
    manifest = json.loads(capsys.readouterr().out)
    directory = Path(manifest.pop("directory"))
    assert directory.is_relative_to(tmp_path / "private")
    assert manifest["schema"] == "kitt-verified-decisions/1" and manifest["training_started"] is False
    assert json.loads((directory / "manifest.json").read_text()) == manifest
    assert manifest["counts"] == {"train": 1, "test": 2}
    items = {}
    for split in ("train", "test"):
        path = directory / f"{split}.jsonl"
        body = path.read_bytes()
        assert hashlib.sha256(body).hexdigest() == manifest["sha256"][path.name]
        for denied in (b"secret", b"private/", b"sensitive-code", b"command", b"dotnet", b"\"node\"", b"\"go\""):
            assert denied not in body
        if os.name != "nt":
            assert S_IMODE(path.stat().st_mode) == 0o600
        items[split] = [json.loads(row) for row in body.splitlines()]
        assert all(row["output"]["hypothesis"] == "check_test_fixture" for row in items[split])
    assert {x["provenance"]["goal"] for x in items["train"]}.isdisjoint(
        x["provenance"]["goal"] for x in items["test"]
    )
    if os.name != "nt":
        assert S_IMODE(directory.stat().st_mode) == 0o700

    assert main([*args, "--no-history"]) == 2
    assert "requires existing local history" in capsys.readouterr().err
