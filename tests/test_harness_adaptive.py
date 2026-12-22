from dataclasses import replace

from kitt.core.turn_command import TurnCommand
from kitt.domain.entities import ModelProfile, SemanticTask
from kitt.harness.adaptive import AdaptiveHarness, begin_trial, goal_outcome

PROFILE = ModelProfile(backend="ollama", model="small", context_window=8192)
TASK = SemanticTask(original_prompt="Implement validation in service.py", intent="IMPLEMENT",
                    paths=["service.py"], confidence=0.95)
CMD = TurnCommand("conv", TASK.original_prompt)


def test_bounded_evolution_survives_reopen_and_rolls_back(monkeypatch, tmp_path):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    engine = AdaptiveHarness(tmp_path / "repo")
    trial = begin_trial(engine, CMD, TASK, PROFILE, ["write_file", "project.test"])
    key = trial.key
    assert trial.recipe == "baseline"
    for i in range(8):
        engine.record(key, "baseline", f"base{i}", True, 1000, 5, 1000)
    assert {engine.choose(key, f"turn{i}") for i in range(100)} == {"baseline", "focus", "proof"}
    for i in range(8):
        engine.record(key, "focus", f"focus{i}", True, 500, 3, 700)
        engine.record(key, "proof", f"proof{i}", True, 400, 6, 1300)
    reopened = AdaptiveHarness(tmp_path / "repo")
    assert reopened.status()["cohorts"][0]["active"] == "focus"
    for i in range(3):
        reopened.record(key, "focus", f"failed{i}", False, 1200, 6, 1500)
    assert reopened.status()["cohorts"][0]["active"] == "baseline"
    assert "focus" not in {reopened.choose(key, f"after{i}") for i in range(100)}
    assert begin_trial(reopened, CMD, TASK, replace(PROFILE, model="other"), ["write_file", "project.test"]).recipe == "baseline"
    assert "service.py" not in reopened.path.read_text()
    assert AdaptiveHarness(tmp_path / "other").status()["cohorts"] == []


def test_unverified_or_fallback_results_never_learn(monkeypatch, tmp_path):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    engine = AdaptiveHarness(tmp_path)
    trial = begin_trial(engine, CMD, TASK, PROFILE, ["write_file"])
    trial.observe_model(replace(PROFILE, model="fallback"), 1000)
    trial.tokens = 1000
    trial.finish(engine, "turn", True)
    assert not engine.status()["cohorts"]
    assert begin_trial(engine, replace(CMD, no_history=True), TASK, PROFILE, ["write_file"]) is None
    assert begin_trial(engine, CMD, TASK, replace(PROFILE, base_url="https://external.example"), ["write_file"]) is None


def test_goal_outcome_requires_isolated_independent_receipts():
    result = {"status": "ITEM_DONE", "contract_checks": {"ok": True, "workspace_verified": True, "steps": [
        {"kind": "test", "isolated_backend": "bubblewrap", "gate_fingerprint": "abc",
         "passed": True, "returncode": 0, "evidence_state": "OUTCOME_SUPPORTED"}
    ]}}
    assert goal_outcome(result) is True
    result["contract_checks"]["steps"][0]["isolated_backend"] = ""
    assert goal_outcome(result) is None
    assert goal_outcome({"status": "BLOCKED", "block_reason": "ENVIRONMENT"}) is None


def test_corrupt_or_future_history_is_preserved(monkeypatch, tmp_path):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    engine = AdaptiveHarness(tmp_path)
    from kitt.security.private_state import secure_write_text
    secure_write_text(engine.path, '{"schema": 999, "future": "keep"}')
    original = engine.path.read_bytes()
    engine.record("key", "baseline", "id", True, 100, 1, 100)
    assert engine.path.read_bytes() == original
    assert engine.choose("key", "turn") == "baseline"
    assert engine.status()["unavailable"]
    secure_write_text(engine.path, "{bad json")
    original = engine.path.read_bytes()
    engine.record("key", "baseline", "id", True, 100, 1, 100)
    assert engine.path.read_bytes() == original


def test_idle_worker_stops_when_foreground_resumes(monkeypatch, tmp_path):
    from unittest.mock import Mock
    from kitt.harness.background import IdleEvolutionWorker

    idle = True
    proc = Mock()
    proc.poll.return_value = None
    launch = Mock(return_value=proc)
    monkeypatch.setattr("kitt.harness.background.subprocess.Popen", launch)
    worker = IdleEvolutionWorker(tmp_path, lambda: idle)
    worker.tick()
    launch.assert_called_once()
    command = launch.call_args.args[0]
    assert command[1:4] == ["-I", "-m", "kitt.interface.cli.main"]
    assert command[-3:] == ["auto", "--root", str(tmp_path)]
    idle = False
    worker.tick()
    proc.terminate.assert_called_once()
    proc.wait.assert_called_once()
    assert worker.process is None
    idle = True
    worker.tick()
    launch.assert_called_once()  # cooldown, no repeated launches


def test_journal_applies_advisory_and_persists_only_attributed_host_receipts(monkeypatch, tmp_path):
    from kitt.core.agent_runtime import DurableTurnJournal
    from kitt.core.turn_events import MetricsRecorded, ToolStarted, ToolCompleted, TurnCompleted
    from kitt.history.database import HistoryDatabase
    from types import SimpleNamespace
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    db = HistoryDatabase(tmp_path)
    journal = DurableTurnJournal(SimpleNamespace(
        history_service=SimpleNamespace(repo=SimpleNamespace(db=db)),
        root_path=tmp_path, config=SimpleNamespace(persistence_enabled=True, history_enabled=True),
    ))
    try:
        probe = begin_trial(journal.adaptive_harness, CMD, TASK, PROFILE, ["write_file"])
        for i in range(8):
            journal.adaptive_harness.record(probe.key, "baseline", f"b{i}", True, 1000, 5, 2000)
            journal.adaptive_harness.record(probe.key, "focus", f"f{i}", True, 500, 3, 1000)
        monkeypatch.setattr(journal.adaptive_harness, "choose", lambda *_: "focus")
        cmd = TurnCommand("conversation", TASK.original_prompt)
        assert "smallest coherent change" in journal.harness_guidance(cmd, TASK, PROFILE, ["write_file"])
        journal.observe_route_model(cmd.conversation_id, cmd.turn_id, PROFILE, 400)
        for event in [
            ToolStarted(tool_name="write_file", args={"path": "service.py"}, call_id="change"),
            ToolCompleted(tool_name="write_file", call_id="change", success=True, metadata={
                "verification": {"ok": True, "status": "PASS", "workspace_verified": True,
                                 "steps": [{"kind": "test", "passed": True, "returncode": 0}]}
            }),
            MetricsRecorded(input_tokens=600, output_tokens=200),
            TurnCompleted(response="done"),
        ]:
            journal._observe_harness_trial(cmd, event, type(event).__name__,
                                           "COMPLETED" if isinstance(event, TurnCompleted) else None)
        assert journal.adaptive_harness.status()["cohorts"][0]["samples"]["focus"] == 9
    finally:
        db.close()
