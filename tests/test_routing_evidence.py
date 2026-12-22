from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_events import ToolCompleted, ToolStarted
from kitt.domain.entities import ModelProfile, RouterConfig, SemanticTask
from kitt.router import evidence as ev
from kitt.router.features import TaskFeatureExtractor
from kitt.composition.runtime import build_turn_processor


PRIMARY = ModelProfile(backend="ollama", model="mini")
ALTERNATE = replace(PRIMARY, model="small")
COMMAND = TurnCommand("conv", "Implement runtime value validation.")
TASK = SemanticTask(original_prompt=COMMAND.prompt, intent="IMPLEMENT", goal="Validate values", confidence=0.95)
FEATURES = TaskFeatureExtractor.from_task(TASK)
VERIFIED = {"verification": {"ok": True, "status": "PASS", "workspace_verified": True,
                             "steps": [{"kind": "test", "passed": True, "returncode": 0}]}}


@pytest.mark.parametrize("override", [
    {"mode": "plan"}, {"mode": "ask"}, {"dry_run": True}, {"no_history": True},
    {"agent_role": "IMPLEMENT"}, {"attachments": {"diagram.png"}},
    {"security_context": SimpleNamespace(principal_type="CONTRACT_VALIDATOR")},
])
def test_cohort_abstains_for_isolated_or_explicit_roles(override):
    assert ev.task_cohort(replace(COMMAND, **override), FEATURES) is None


def test_cohorts_and_bounded_recent_stats_are_private(monkeypatch, tmp_path):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    clock = SimpleNamespace(time=lambda: 100_000)
    monkeypatch.setattr(ev, "time", clock)
    store = ev.RouteEvidenceStore(tmp_path, enabled=True)
    cohort, key = ev.task_cohort(COMMAND, FEATURES), ev.profile_key(PRIMARY)
    for i in range(30):
        store.record(cohort, key, f"secret-turn-{i}", True, 1000 + i)
    store.record(cohort, key, "secret-turn-29", False, 50)
    summaries = store.summarize(cohort, (key,))
    assert summaries[key] == ev.OutcomeSummary(24, 24, 1017.5)
    assert store.summarize(cohort, (ev.profile_key(replace(PRIMARY, quantization="Q8")),)) == {}
    assert store.summarize(cohort + ":other", (key,)) == {}
    assert ev.RouteEvidenceStore(tmp_path / "other-workspace", enabled=True).summarize(cohort, (key,)) == {}
    saved = store._path.read_text()
    assert "secret-turn" not in saved and ":11434" not in saved and "mini" not in saved
    clock.time = lambda: 100_000 + ev._MAX_AGE_SECONDS + 1
    assert store.summarize(cohort, (key,)) == {}


def test_policy_abstains_until_mature_and_keeps_quality_first():
    assert ev.prefer_challenger(ev.OutcomeSummary(8, 8, 900), ev.OutcomeSummary(7, 7, 100)) is None
    assert ev.prefer_challenger(ev.OutcomeSummary(8, 8, 900), ev.OutcomeSummary(8, 7, 100)) is None
    assert ev.prefer_challenger(ev.OutcomeSummary(8, 8, 900), ev.OutcomeSummary(8, 8, 850)) is None
    assert "20%" in ev.prefer_challenger(ev.OutcomeSummary(8, 8, 900), ev.OutcomeSummary(8, 8, 500))
    assert ev.prefer_challenger(ev.OutcomeSummary(20, 10, 100), ev.OutcomeSummary(20, 20, 600)) == "higher verified completion rate"


def test_adaptive_comparison_is_same_profile_authority_only():
    assert ev.comparable_profiles(PRIMARY, ALTERNATE)
    assert not ev.comparable_profiles(PRIMARY, replace(ALTERNATE, base_url="http://localhost:11435"))
    assert not ev.comparable_profiles(PRIMARY, replace(ALTERNATE, credential_ref="auth:other"))
    assert not ev.comparable_profiles(PRIMARY, replace(ALTERNATE, supports_tools=True))
    assert ev.profile_key(replace(PRIMARY, base_url="https://public.example")) is None


def _trial(metadata, *, success=True):
    trial = ev.RoutingTrial("cohort", "execute", ev.profile_key(PRIMARY))
    trial.observe_model(PRIMARY, 1200)
    trial.observe_tool(ToolStarted(tool_name="write_file", call_id="change", args={"path": "code.py"}))
    trial.observe_tool(ToolCompleted(tool_name="write_file", call_id="change", success=success, metadata=metadata))
    return trial


def test_learning_needs_authoritative_receipt_and_single_response_identity():
    assert _trial({}).terminal_outcome("COMPLETED", SimpleNamespace()) is None
    assert _trial({"verification": {"ok": True, "status": "PASS", "steps": []}}).terminal_outcome("COMPLETED", SimpleNamespace()) is None
    trial = _trial(VERIFIED)
    assert trial.terminal_outcome("COMPLETED", SimpleNamespace()) is True
    assert trial.terminal_outcome("COMPLETED", SimpleNamespace(edit_result=object())) is None
    assert trial.terminal_outcome("CANCELLED", SimpleNamespace()) is None
    trial.observe_model(ALTERNATE, 200)
    assert trial.terminal_outcome("COMPLETED", SimpleNamespace()) is None


def test_unresolved_failed_validation_is_learning_signal_not_timeout_or_user_denial():
    failed = {"verification": {"ok": False, "status": "FAIL", "diagnostics": [{"ok": False, "path": "code.py"}]}}
    assert _trial(failed, success=False).terminal_outcome("FAILED", SimpleNamespace()) is False
    assert _trial(failed, success=False).terminal_outcome("COMPLETED", SimpleNamespace()) is None
    timed_out = {"verification": {"ok": False, "status": "TIMED_OUT", "diagnostics": [{"ok": False, "path": "code.py"}]}}
    assert _trial(timed_out, success=False).terminal_outcome("FAILED", SimpleNamespace()) is None


def test_unknown_mutations_invalidate_evidence_and_registered_check_restores_it():
    trial = _trial(VERIFIED)
    trial.observe_tool(ToolStarted(tool_name="run_command", call_id="generic"))
    assert trial.terminal_outcome("COMPLETED", SimpleNamespace()) is None
    trial.observe_tool(ToolStarted(tool_name="kitt_runtime", call_id="test", args={"operation": "project.test"}))
    trial.observe_tool(ToolCompleted(tool_name="kitt_runtime", call_id="test", success=True, metadata={
        "project_verification": {"source": "registered_project_gate", "state": "OUTCOME_SUPPORTED"},
        "sandbox": {"strong": True, "network_isolated": True}, "returncode": 0, "cancelled": False, "timed_out": False,
    }))
    assert trial.terminal_outcome("COMPLETED", SimpleNamespace()) is True


def test_real_route_resolver_applies_learning_with_abstention_and_preserves_explicit_binding(monkeypatch, tmp_path):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    processor = build_turn_processor(root_dir=str(tmp_path), config=RuntimeConfig(
        persistence_enabled=False, history_enabled=False, semantic_mode="local", decision_mode="auto"))
    try:
        processor.router.config = RouterConfig(profiles={"execute": PRIMARY, "alt": ALTERNATE}, routing={
            "code-generation": "execute", "decision-escalation": "alt"})
        store = ev.RouteEvidenceStore(tmp_path, enabled=True)
        selected = []
        processor.turn_journal = SimpleNamespace(routing_evidence=store, begin_route_trial=lambda *args: selected.append(args[2]))
        assert processor._resolve_execution_profile(COMMAND, TASK)[0] == "execute"
        cohort = ev.task_cohort(COMMAND, FEATURES)
        for i in range(8):
            store.record(cohort, ev.profile_key(PRIMARY), f"baseline-{i}", True, 1200)
            store.record(cohort, ev.profile_key(ALTERNATE), f"alt-{i}", True, 750)
        name, _, route, _ = processor._resolve_execution_profile(COMMAND, TASK)
        assert name == "alt" and any("Observed same-task" in reason for reason in route.reasons)
        assert processor._resolve_execution_profile(replace(COMMAND, no_history=True), TASK)[0] == "execute"
        assert processor._resolve_execution_profile(replace(COMMAND, dry_run=True), TASK)[0] == "execute"
        processor.router.config.routing["decision"] = "off"
        assert processor._resolve_execution_profile(COMMAND, TASK)[0] == "execute"
        assert selected == ["execute", "alt"]
    finally:
        if hasattr(processor, "turn_journal"):
            del processor.turn_journal
        processor.close()
        processor.registry.close()
