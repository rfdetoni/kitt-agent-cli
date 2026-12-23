"""Bounded selective rescue exercises real fixtures; sandbox transport is simulated."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from kitt.domain.entities import ModelProfile
from kitt.goals import rescue_trials as trials
from kitt.domain.rescue_protocol import RESCUE_HYPOTHESES, RESCUE_OPTIONS
from kitt.security.capabilities import CAP_PROCESS_RUN, CAP_REPO_READ, CAP_REPO_WRITE
from kitt.security.context import ExecutionSecurityContext
from kitt.security.workspace_fs import WorkspaceFileSystem
from kitt.tools.build_detector import VerificationStep
from kitt.tools.models import ToolResult
from kitt.tools.process_runner import ProcessResult

_BEFORE = "    return a - b\n"
_GOOD = "    return a + b\n"
_BAD = "    return a * b\n"
_START = "def add(a, b):\n" + _BEFORE
_CHECK = VerificationStep("python.tests", [sys.executable, "-m", "unittest", "-v", "test_calc"], 30)
_TEST = """import unittest
from calc import add

class TestCalc(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)

    def test_zero(self):
        self.assertEqual(add(0, 0), 0)
"""


@pytest.fixture()
def trial(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    for name, value in {"calc.py": _START, "test_calc.py": _TEST, "other.txt": "original"}.items():
        (root / name).write_text(value)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    monkeypatch.setenv(trials.RESCUE_TRIALS_ENV, "1")
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(trials.BuildDetector, "project_steps", lambda _self: {"fixture": (_CHECK,)})
    monkeypatch.setattr(trials.ExecutionSandbox, "bubblewrap_executable", lambda *_a, **_kw: "/fixture/bwrap")
    monkeypatch.setattr(trials, "redact_for_review", lambda _, value: (value, [], 0))
    witnessed = []
    proposals = []
    applied = []
    behavior = SimpleNamespace(make_stale=False, refuse=False, alternatives=(_GOOD, _BAD))

    class Model:
        def __init__(self, **kwargs):
            assert not kwargs["profile"].supports_tools
            assert kwargs["bounded_once"] and kwargs["endpoint_policy"]
            self.idx = kwargs["pass_index"] - 1

        def __call__(self, _system, payload):
            body = json.loads(payload)
            assert set(body) == {"category", "hypothesis", "source"}
            assert body["source"] == _START
            proposals.append(body["hypothesis"])
            alternative = behavior.alternatives[self.idx]
            return json.dumps({"before": _BEFORE, "after": alternative}) if alternative is not None else "{}"

    def sandbox_adapter(path):
        def run(argv, **kwargs):
            assert kwargs["require_strong_sandbox"] and kwargs["preinstalled_toolchain_only"]
            assert kwargs["sandbox_profile"] == "workspace-write"
            assert argv == _CHECK.argv
            assert path != root and not (path / ".git").exists()
            witnessed.append(path.name)
            if behavior.make_stale and path.name == "candidate-0":
                (root / "other.txt").write_text("changed after snapshot")
            p = subprocess.run(argv, cwd=path, capture_output=True, text=True, timeout=5, check=False)
            return ProcessResult(
                argv, p.returncode, p.stdout, p.stderr, 0,
                sandbox_backend="bubblewrap", sandbox_strong=True, sandbox_network_isolated=True,
            )
        return SimpleNamespace(run=run)

    def promote(name, args, **kwargs):
        assert name == "write_file" and kwargs["origin"] == "SCHEDULE"
        assert kwargs["security_context"].turn_id == "turn"
        assert kwargs["verified_content_hash"] == hashlib.sha256(args["content"].encode()).hexdigest()
        digest = WorkspaceFileSystem(root).atomic_write(
            args["path"], args["content"], expected_exists=True, expected_sha256=args["expected_content_hash"],
        )
        applied.append(digest)
        return ToolResult(True, "", metadata={"content_hash": digest})

    def permission(tool, args, **kwargs):
        assert kwargs["executable_identity"] == "GOAL:goal"
        return "REQUIRE_APPROVAL" if behavior.refuse and tool == "write_file" else "ALLOW"

    monkeypatch.setattr(trials, "ReviewModelCall", Model)
    monkeypatch.setattr(trials, "_runner", sandbox_adapter)
    runtime = SimpleNamespace(
        canonical_root=root, workspace_id="workspace",
        policy=SimpleNamespace(
            autonomy=SimpleNamespace(level="autonomous"), evaluate_tool=permission,
            reserve_automatic_action=lambda *_a, **_kw: SimpleNamespace(allowed=True),
        ),
        processor=SimpleNamespace(execution_budgets={
            "turn": SimpleNamespace(remaining_duration_ms=lambda: 60_000, reserve_tool_call=lambda **_: None),
        }),
        registry=SimpleNamespace(execute_tool=promote),
    )
    security = ExecutionSecurityContext(
        "workspace", "conv", "turn", "SCHEDULE", "GOAL", "goal",
        frozenset({CAP_PROCESS_RUN, CAP_REPO_READ, CAP_REPO_WRITE}), "trace",
    )
    goal = SimpleNamespace(id="goal", conversation_id="conv", started_at=time.time(), max_wall_seconds=60)
    item = SimpleNamespace(paths=["calc.py"], attempts=3)
    profiles = [(name, ModelProfile(backend="local", model=name, base_url="http://127.0.0.1:9800/v1", context_window=8192))
                for name in ("first", "second")]
    event = SimpleNamespace(metadata={
        "project_verification": {
            "source": "registered_project_gate", "state": "EXERCISED", "step": _CHECK.name, "argv": _CHECK.argv,
        },
        "sandbox": {"backend": "bubblewrap", "strong": True, "network_isolated": True},
        "cancelled": False, "timed_out": False, "returncode": 1,
    })

    def execute(*, context=security):
        diagnostic = "test_assertion"
        return trials.run_rescue_trials(
            runtime, goal, item, context, "turn", {}, diagnostic=diagnostic, event=event,
            profiles=profiles, options={name: RESCUE_HYPOTHESES[name] for name in RESCUE_OPTIONS[diagnostic]},
            lease_current=lambda: True,
        )

    return SimpleNamespace(execute=execute, root=root, behavior=behavior, witnessed=witnessed,
                           proposals=proposals, applied=applied, security=security, profiles=profiles)


def test_selective_first_pass_avoids_eager_second_model_and_gate(trial):
    result = trial.execute()
    assert (result.status, result.hypothesis) == ("parallel_verified_edit", "compare_expected_actual")
    assert trial.witnessed == ["baseline", "candidate-0"]
    assert len(trial.applied) == 1 and len(trial.proposals) == 1
    assert (result.model_attempts, result.gate_attempts) == (1, 2)
    assert result.wall_ms > 0
    # Baseline eager policy always requested two models and three gates for this
    # exact fixture; the selective policy keeps the same verified result.
    assert (trial.root / "calc.py").read_text() == _START.replace(_BEFORE, _GOOD)


@pytest.mark.parametrize(("first", "expected_gates"), [(_BAD, 3), (None, 2)])
def test_second_alternative_only_after_failed_or_malformed_first(trial, first, expected_gates):
    trial.behavior.alternatives = (first, _GOOD)
    result = trial.execute()
    assert result.status == "parallel_verified_edit"
    assert (result.model_attempts, result.gate_attempts) == (2, expected_gates)
    assert len(trial.applied) == 1 and len(trial.proposals) == 2
    assert (trial.root / "calc.py").read_text() == _START.replace(_BEFORE, _GOOD)


def test_shared_source_prefix_precedes_only_variable_hypothesis(trial, monkeypatch):
    # The same fixed source/diagnostic prefix is positioned before the
    # changing hypothesis; no previous deliberation or raw test log is added.
    trial.behavior.alternatives = (_BAD, _GOOD)
    original = trials.ReviewModelCall
    payloads = []
    class Capture(original):
        def __call__(self, system, payload):
            payloads.append((system, payload.split(', "hypothesis":')[0]))
            return super().__call__(system, payload)
    monkeypatch.setattr(trials, "ReviewModelCall", Capture)
    assert trial.execute().status == "parallel_verified_edit"
    assert len(payloads) == 2 and payloads[0] == payloads[1]


@pytest.mark.parametrize(("attribute", "value", "expected"), [
    ("make_stale", True, "parallel_stale"),
    ("refuse", True, None),
    ("alternatives", (_BAD, _BAD), "parallel_no_distinct_variants"),
    ("alternatives", ("    __import__('os')._exit(0)\n", _BAD), "parallel_not_verified"),
    ("alternatives", ("    raise __import__('unittest').SkipTest('reason')\n", _BAD), "parallel_not_verified"),
])
def test_no_unauthorized_stale_or_unexercised_promotion(trial, attribute, value, expected):
    setattr(trial.behavior, attribute, value)
    result = trial.execute()
    assert (result.status if result else None) == expected
    assert not trial.applied and (trial.root / "calc.py").read_text() == _START


def test_automatic_trials_require_already_trusted_small_literal_loopback(trial, monkeypatch):
    from dataclasses import replace

    monkeypatch.delenv(trials.RESCUE_TRIALS_ENV)
    assert trial.execute() is None
    assert not trial.witnessed and not trial.proposals
    profile = trial.profiles[0][1]
    trials.ProviderEndpointTrustStore().trust(profile.backend, profile.base_url)
    assert trials._selective_enabled(trial.profiles)
    for alternate in (
        replace(profile, model="remote", base_url="https://external.example/v1"),
        replace(profile, model="lan", base_url="http://192.168.1.2:9800/v1", trust_local_network=True),
        replace(profile, model="large", context_window=32768),
        replace(profile, model=profile.model + ":latest"),
        replace(profile, model="localhost", base_url="http://localhost:9800/v1"),
    ):
        assert not trials._selective_enabled([trial.profiles[0], ("other", alternate)])
    monkeypatch.setenv(trials.RESCUE_TRIALS_ENV, "0")
    assert trial.execute() is None
    monkeypatch.delenv(trials.RESCUE_TRIALS_ENV)
    assert trial.execute().status == "parallel_verified_edit"
    assert len(trial.proposals) == 1


def test_provider_failure_stops_bounded_candidate_budget(trial, monkeypatch):
    from kitt.domain.providers import ProviderConnectionError

    original = trials.ReviewModelCall
    class Unavailable(original):
        def __call__(self, *_args):
            raise ProviderConnectionError("model unavailable")
    monkeypatch.setattr(trials, "ReviewModelCall", Unavailable)
    result = trial.execute()
    assert result.status == "parallel_not_verified"
    assert (result.model_attempts, result.gate_attempts) == (1, 1)
    assert not trial.applied


def test_restricted_principal_does_not_read_snapshot(trial, monkeypatch):
    from dataclasses import replace

    def refuse_snapshot(_):
        pytest.fail("Partial workspace authority must abstain before snapshot")

    monkeypatch.setattr(trials, "_snapshot", refuse_snapshot)
    assert trial.execute(context=replace(trial.security, path_scope=frozenset({"calc.py"}))) is None
    assert not trial.witnessed and not trial.proposals


@pytest.mark.parametrize(("summary", "expected"), [
    ("2 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out;", True),
    ("1 passed; 0 failed; 2 ignored; 0 measured; 0 filtered out;", False),
    ("1 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out;", False),
    ("0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out;", False),
    ("", False),
])
def test_cargo_requires_same_actual_test_activity(summary, expected):
    step = VerificationStep("rust.tests", ["cargo", "test", "--offline", "--quiet"])
    baseline = ProcessResult(step.argv, 101,
                             "test result: FAILED. 1 passed; 1 failed; 1 ignored; 0 measured; 0 filtered out;", "", 1)
    result = ProcessResult(step.argv, 0, f"test result: ok. {summary}", "", 1)
    assert trials._valid_gate_repair(step, trials._test_activity(step, baseline), result) is expected


def test_canonical_verified_write_rejects_missing_scheduler_fence(trial):
    from kitt.tools.registry_core import ToolRegistry

    registry = object.__new__(ToolRegistry)
    result = registry.execute_tool(
        "write_file", {"path": "calc.py", "content": _GOOD, "expected_content_hash": "a" * 64},
        security_context=trial.security, origin="SCHEDULE", verified_content_hash="b" * 64,
    )
    assert not result.success and "fenced goal" in result.error


@pytest.mark.skipif(sys.platform == "win32", reason="A/B inventory uses local Bubblewrap host")
def test_git_inventory_is_bounded_before_returning_output(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for i in range(20):
        (tmp_path / f"long-source-file-{i:03}.py").write_text("pass\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    monkeypatch.setattr(trials, "_MAX_GIT_BYTES", 64)
    with pytest.raises(ValueError, match="byte limit"):
        trials._git(tmp_path, "ls-files", "--stage", "-z")
