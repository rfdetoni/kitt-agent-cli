"""F5 (v1.1): no per-round deepcopy, lazy startup, frozen prefix budget.

- TaskPlan round path (context/host_state) performs zero deepcopy and
  reuses one immutable snapshot; external returns stay isolated copies.
- Importing the composition root loads almost nothing; building a runtime
  for the first local turn loads no TUI/surfaces/backend/scheduling/
  goals-executor/refiner/dreaming/extensions modules. Those materialize
  at their point of use (registry proxy, start(), property access).
- The frozen prefix is never truncated for a tight budget; required live
  segments that no longer fit fail explicitly instead.
"""
from __future__ import annotations

import copy
import subprocess
import sys
from pathlib import Path

import pytest
from kitt_protocol import CacheRegion, ContextKind, ContextStability, ContextTrust

from kitt.application.context_envelope import ContextEnvelopeBuilder
from kitt.core.task_plan import TaskPlanCoordinator
from tests.test_plan_differential_revision import Context, Ledger

ROOT = Path(__file__).resolve().parents[1]


def _coordinator(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    plans = TaskPlanCoordinator(Ledger(), tmp_path)
    plans.submit(
        "conv", "turn",
        {"schema_version": 1, "objective": "t", "tasks": [
            {"local_id": "T01", "title": "i", "role": "IMPLEMENT",
             "paths": ["a.py"], "check_ids": [], "depends_on": []}]},
        Context(),
    )
    return plans


def test_task_plan_round_path_has_zero_deepcopy(tmp_path, monkeypatch):
    plans = _coordinator(tmp_path)
    calls = []
    real = copy.deepcopy

    def counting(obj, memo=None):
        calls.append(obj)
        return real(obj, memo)

    monkeypatch.setattr(copy, "deepcopy", counting)
    envelope = {"schema_version": 1, "epoch": "turn", "segments": []}
    for _ in range(5):
        envelope = plans.context(envelope, "conv", "turn")
        plans.host_state("conv", "turn")
        plans.verification_snapshot("conv", "turn")
    assert calls == []
    # Unchanged host state is reattached by digest, not rebuilt per round.
    assert plans.context(envelope, "conv", "turn") is envelope


def test_task_plan_snapshot_is_immutable_and_returns_are_isolated(tmp_path):
    plans = _coordinator(tmp_path)
    snapshot = plans._plan_snapshot("conv", "turn")
    assert plans._plan_snapshot("conv", "turn") is snapshot
    leaked = plans.inspect("conv", "turn")
    leaked["tasks"][0]["status"] = "VERIFIED"
    view = plans.next("conv", "turn")
    view["plan"]["tasks"][0]["status"] = "VERIFIED"
    assert plans.inspect("conv", "turn")["tasks"][0]["status"] == "PENDING"
    # A write replaces the snapshot; the old one stays untouched.
    plans.patch("conv", "turn", 1, [{"local_id": "T01", "title": "u"}], Context())
    assert plans._plan_snapshot("conv", "turn") is not snapshot
    assert snapshot["tasks"][0]["title"] == "i"
    assert plans.inspect("conv", "turn")["tasks"][0]["title"] == "u"


def test_composition_import_and_build_stay_lazy():
    script = """
import sys, tempfile
from kitt.composition.runtime import KittRuntime
imported = [m for m in sys.modules if m.startswith("kitt")]
assert len(imported) <= 10, imported
from kitt.core.runtime_config import RuntimeConfig
with tempfile.TemporaryDirectory() as root:
    runtime = KittRuntime.build(
        root, RuntimeConfig(history_enabled=False, persistence_enabled=False))
    try:
        absent = ("kitt.interface", "kitt.surfaces", "kitt.backend_ir",
                  "kitt.scheduling", "kitt.goals.executor",
                  "kitt.harness.refiner", "kitt.dreaming", "kitt.extensions",
                  "prompt_toolkit")
        loaded = [m for m in sys.modules if m.startswith(absent)]
        assert not loaded, loaded
        assert runtime._goal_scheduler is None
        assert runtime._wake_scheduler is None
        # Registry proxy materializes on first tool use and syncs back.
        assert runtime.registry.surface_service.capabilities()["protocol"] == "surface.v1"
        assert runtime.registry.surface_service is runtime.surface_service
        assert "kitt.surfaces.service" in sys.modules
    finally:
        runtime.close()
    # Shutdown never constructed the schedulers just to stop them.
    assert runtime._goal_scheduler is None
    assert runtime._wake_scheduler is None
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=30,
                   cwd=ROOT, capture_output=True)


def test_required_live_segment_fails_explicitly_when_prefix_eats_budget():
    builder = ContextEnvelopeBuilder("turn", max_tokens=300)
    builder.add(
        ContextKind.SYSTEM_INSTRUCTION, "contract " * 200,
        source="kitt", trust=ContextTrust.TRUSTED,
        stability=ContextStability.BUILD, priority=100,
        cache_region=CacheRegion.FROZEN_PREFIX, lifecycle="build")
    builder.add(
        ContextKind.OUTPUT_CONTRACT,
        {"instructions": "Mandatory: never mutate.", "planning_mode": False},
        source="run-coordinator", trust=ContextTrust.TRUSTED,
        stability=ContextStability.TURN, priority=97,
        cache_region=CacheRegion.LIVE_ZONE, lifecycle="turn")
    # The frozen prefix stays whole; the required live segment cannot fit
    # and must fail loudly instead of the prefix being silently shrunk.
    with pytest.raises(ValueError, match="exceeds the token budget"):
        builder.build()
