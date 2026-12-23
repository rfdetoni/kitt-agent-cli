from dataclasses import replace

import pytest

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


def test_verified_throughput_counts_wall_failures_and_rolls_back(monkeypatch, tmp_path):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    engine = AdaptiveHarness(tmp_path / "repo")
    key = begin_trial(engine, CMD, TASK, PROFILE, ["write_file"]).key
    # Model-only timings incorrectly favor proof. Actual wallet durations
    # include tool/verification work and select focus instead.
    for i in range(8):
        engine.record(key, "baseline", f"b{i}", True, 1000, 3, 1000,
                      wall_ms=60_000, tool_calls=3, failed_tools=1, cost=0.01)
        engine.record(key, "focus", f"f{i}", True, 800, 2, 800,
                      wall_ms=30_000, tool_calls=2, failed_tools=0, cost=0.008)
        engine.record(key, "proof", f"p{i}", True, 100, 2, 600,
                      wall_ms=90_000, tool_calls=2, failed_tools=0, cost=0.005)
    status = engine.status()["cohorts"][0]
    assert status["active"] == "focus"
    assert status["objective"] == "verified_tasks_per_minute"
    assert status["observed_tasks_per_minute"] == {"baseline": 1.0, "focus": 2.0, "proof": 0.667}
    for i in range(3):
        engine.record(key, "focus", f"failed{i}", False, 10, 1, 100,
                      wall_ms=60_000, tool_calls=1, failed_tools=1, cost=0.001)
    status = AdaptiveHarness(tmp_path / "repo").status()["cohorts"][0]
    assert status["active"] == "baseline"
    assert status["observed_tasks_per_minute"]["focus"] == pytest.approx(8 * 60_000 / 420_000, abs=0.001)
    assert "focus" not in {engine.choose(key, f"later{i}") for i in range(100)}


@pytest.mark.parametrize("regression", ["calls", "tokens", "tools", "failed", "cost"])
def test_wall_promotion_cannot_buy_throughput_with_resource_regression(monkeypatch, tmp_path, regression):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    engine = AdaptiveHarness(tmp_path / "repo")
    key = begin_trial(engine, CMD, TASK, PROFILE, ["write_file"]).key
    for i in range(8):
        engine.record(key, "baseline", f"b{i}", True, 1000, 3, 1000,
                      wall_ms=60_000, tool_calls=3, failed_tools=1, cost=0.01)
        engine.record(key, "focus", f"f{i}", True, 500,
                      4 if regression == "calls" else 3, 1100 if regression == "tokens" else 1000,
                      wall_ms=30_000, tool_calls=4 if regression == "tools" else 3,
                      failed_tools=2 if regression == "failed" else 1,
                      cost=0.02 if regression == "cost" else 0.01)
    assert engine.status()["cohorts"][0]["active"] == "baseline"


def test_legacy_history_survives_upgrade_but_wall_evidence_can_revert(monkeypatch, tmp_path):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    engine = AdaptiveHarness(tmp_path / "repo")
    key = begin_trial(engine, CMD, TASK, PROFILE, ["write_file"]).key
    for i in range(8):
        engine.record(key, "baseline", f"old-b{i}", True, 1000, 3, 1000)
        engine.record(key, "focus", f"old-f{i}", True, 500, 2, 800)
    assert engine.status()["cohorts"][0]["active"] == "focus"
    for i in range(8):
        engine.record(key, "baseline", f"b{i}", True, 1000, 3, 1000,
                      wall_ms=10_000, tool_calls=3)
        if i == 7:
            assert engine.status()["cohorts"][0]["active"] == "focus"
        engine.record(key, "focus", f"f{i}", True, 500, 2, 800,
                      wall_ms=20_000, tool_calls=2)
    state = AdaptiveHarness(tmp_path / "repo").status()["cohorts"][0]
    assert state["active"] == "baseline" and state["samples"]["focus"] == 16
    assert state["wall_samples"]["focus"] == 8


def test_unattributed_wallet_requests_cannot_train(monkeypatch, tmp_path):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    engine = AdaptiveHarness(tmp_path)
    trial = begin_trial(engine, CMD, TASK, PROFILE, ["write_file"])
    trial.observe_model(PROFILE, 100)
    trial.tokens = 100
    trial.finish(engine, "turn", True, usage={"model_calls": 2, "child_model_calls": 0, "subagents": 0,
                 "duration_ms": 200, "total_tokens": 200, "tool_calls": 1, "cost": 0})
    assert engine.status()["cohorts"] == []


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
    from kitt.core.execution_budget import ExecutionBudgetLedger
    from kitt_protocol import ExecutionBudget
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
        now = [0.0]
        wallet = ExecutionBudgetLedger(ExecutionBudget(
            max_model_calls=3, max_input_tokens=1000, max_output_tokens=1000, max_total_tokens=2000,
            max_cost=1, max_duration_ms=60_000, max_tool_calls=4, max_subagents=0,
        ), clock=lambda: now[0])
        journal.processor.execution_budgets = {cmd.turn_id: wallet}
        wallet.reserve_model_call(input_tokens=600)
        wallet.record_model_output(output_tokens=200)
        wallet.reserve_tool_call()
        now[0] = 1.4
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
        receipt = journal.adaptive_harness.status()["cohorts"][0]
        assert receipt["samples"]["focus"] == 9 and receipt["wall_samples"]["focus"] == 1
        assert receipt["observed_tasks_per_minute"]["focus"] == pytest.approx(60_000 / 1400, abs=0.001)
    finally:
        db.close()
