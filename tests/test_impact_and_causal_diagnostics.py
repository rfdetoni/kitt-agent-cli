"""Integrated verification against a real synthetic Python repository."""

import os
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace

from kitt.index.repository import RepositoryIndex
from kitt.security.capabilities import CAP_REPO_READ
from kitt.security.context import ExecutionSecurityContext
from kitt.tools.build_detector import BuildDetector
from kitt.tools.handlers import ToolContext
from kitt.tools.handlers.files import ReadFileHandler
from kitt.tools.policy_engine import PolicyEngine
from kitt.validation.orchestrator import VerificationOrchestrator
from kitt.validation.process_diagnostics import diagnostic_read_scope, source_diagnostics


def _make_project(root):
    (root / "tests").mkdir()
    (root / "calculation.py").write_text(
        "def calculate_total(x):\n"
        "    token = 'sk-abcdef0123456789abcdefghijk'\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    (root / "checkout.py").write_text(
        "from calculation import calculate_total\n"
        "def purchase_value(x):\n"
        "    return calculate_total(x)\n",
        encoding="utf-8",
    )
    (root / "tests/test_customer.py").write_text(
        "from checkout import purchase_value\n"
        "def test_receipt():\n"
        "    assert purchase_value(4) == 5\n",
        encoding="utf-8",
    )
    for j in range(39):
        (root / f"tests/test_unrelated_{j:02d}.py").write_text(
            f"def test_unrelated_{j}():\n    assert {j} == {j}\n",
            encoding="utf-8",
        )


def test_real_verifier_runs_transitive_test_without_replacing_full(tmp_path):
    _make_project(tmp_path)
    calls = []

    def fixture_runner(argv, **kwargs):
        assert kwargs["require_strong_sandbox"] and kwargs["preinstalled_toolchain_only"]
        assert kwargs["sandbox_profile"] == "workspace-write"
        calls.append(list(argv))
        # The test owns every fixture file; it tests command semantics, not
        # the production sandbox. No fake isolated-backend receipt.
        result = subprocess.run(
            [sys.executable, "-B", *argv[1:]], cwd=tmp_path, capture_output=True,
            text=True, timeout=30, check=False,
            env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        )
        return SimpleNamespace(returncode=result.returncode, stdout=result.stdout, stderr=result.stderr)

    with RepositoryIndex(tmp_path, in_memory=True) as index:
        assert index.build_or_update()["state"] == "READY"
        detector = BuildDetector(str(tmp_path), repository_index=index)
        assert detector.plan_verification(["calculation.py"]) == []
        verifier = VerificationOrchestrator(
            tmp_path, SimpleNamespace(run=fixture_runner),
            full_enabled=False, repository_index=index,
        )
        asked = []

        def deny(step):
            asked.append(step.argv)
            return False

        denied = verifier.verify(["calculation.py"], allow_targeted_project_check=deny)
        assert asked and not calls and not denied.workspace_verified

        focused = verifier.verify(["calculation.py"], allow_targeted_project_check=lambda _: True)
        assert calls == [["python3", "-m", "pytest", "-q", "tests/test_customer.py"]]
        assert focused.ok and not focused.workspace_verified and not focused.full_verification
        assert "1 passed" in focused.steps[0].output
        assert not focused.steps[0].isolated_backend

        # Disable a host-optional linter here to exercise only Python tests.
        verifier.detector.ruff_executable = lambda: None
        full = verifier.verify(["calculation.py"], force_full=True)
        assert calls[-1] == ["python3", "-m", "pytest", "-q"]
        assert full.ok and full.workspace_verified and full.full_verification
        assert "40 passed" in full.steps[-1].output
        print("Python fixture: focused 1/40 collected tests (97.5% fewer); final suite still runs all 40.")


def test_impact_falls_back_when_graph_is_partial_or_language_unverified(tmp_path):
    _make_project(tmp_path)
    (tmp_path / "test_calculation.py").write_text("def test_sibling(): pass\n", encoding="utf-8")
    with RepositoryIndex(tmp_path, in_memory=True, max_files=1) as index:
        assert index.build_or_update()["state"] == "PARTIAL"
        detector = BuildDetector(str(tmp_path), repository_index=index)
        assert detector.plan_verification(["calculation.py"], impact=True)[0].argv[-1:] == [
            "test_calculation.py"
        ]
    with RepositoryIndex(tmp_path, in_memory=True) as index:
        index.build_or_update()
        detector = BuildDetector(str(tmp_path), repository_index=index)
        assert detector.plan_verification(["calculation.py", "manifest.toml"], impact=True)[0].argv[-1:] == [
            "test_calculation.py"
        ]


def test_causal_context_checks_scope_version_and_redacts_source(tmp_path):
    _make_project(tmp_path)
    error = "calculation.py:3:5: error: bad arithmetic"
    with RepositoryIndex(tmp_path, in_memory=True) as index:
        index.build_or_update()
        opts = {"repository_index": index}
        # Compiler output alone cannot authorize source reads.
        assert "causal_context" not in source_diagnostics("", error, tmp_path, **opts)[0]
        context = ExecutionSecurityContext(
            workspace_id="ws", conversation_id="conv", turn_id="turn", origin="MODEL",
            principal_type="CHILD", principal_id="child", trace_id="trace",
            capabilities=frozenset({CAP_REPO_READ}), path_scope=frozenset({"calculation.py"}),
        )
        registry = SimpleNamespace(root_path=tmp_path, policy=PolicyEngine(str(tmp_path)))
        explicit_read = ToolContext(registry, "turn", "conv", "ws", "MODEL", context)
        assert ReadFileHandler().execute({"path": "calculation.py"}, explicit_read).success
        assert not ReadFileHandler().execute({"path": "checkout.py"}, explicit_read).success
        scope = diagnostic_read_scope(registry, context)
        result = source_diagnostics("", error, tmp_path, **opts, path_allowed=scope)[0]["causal_context"]
        assert result["symbol"] == "calculate_total"
        assert result["symbol_start"] == result["excerpt_start"] == 1
        assert "return x + 1" in result["excerpt"]
        assert "abcdefghijk" not in result["excerpt"]
        assert "[REDACTED]" in result["excerpt"]
        assert result["inferred_calls"] == []
        result = source_diagnostics("", error, tmp_path, **opts, path_allowed=lambda _: True)[0]["causal_context"]
        assert any(edge["file"] == "checkout.py" and edge["direction"] == "upstream"
                   for edge in result["inferred_calls"])

        (tmp_path / "calculation.py").write_text("def replaced():\n    return 0\n", encoding="utf-8")
        assert "causal_context" not in source_diagnostics(
            "", error, tmp_path, **opts, path_allowed=scope,
        )[0]


def test_causal_context_rejects_sensitive_root_and_dependency_paths(tmp_path):
    _make_project(tmp_path)
    (tmp_path / "Secrets").mkdir()
    (tmp_path / "Secrets/private.py").write_text(
        "def internal_total(value):\n    return value + 7\n", encoding="utf-8",
    )
    (tmp_path / "checkout.py").write_text(
        "from Secrets.private import internal_total\n"
        "def purchase_value(x):\n    return internal_total(x)\n", encoding="utf-8",
    )
    context = ExecutionSecurityContext(
        workspace_id="ws", conversation_id="conv", turn_id="turn", origin="MODEL",
        principal_type="USER", principal_id="user", trace_id="trace",
        capabilities=frozenset({CAP_REPO_READ}),
    )
    registry = SimpleNamespace(root_path=tmp_path, policy=PolicyEngine(str(tmp_path)))
    scope = diagnostic_read_scope(registry, context)
    assert scope("checkout.py")
    assert not scope("Secrets/private.py")
    assert not scope("certs/client.PEM")

    with RepositoryIndex(tmp_path, in_memory=True) as index:
        index.build_or_update()
        opts = {"repository_index": index}
        protected = "Secrets/private.py:2:5: error: invalid data"
        assert "causal_context" in source_diagnostics(
            "", protected, tmp_path, **opts, path_allowed=lambda _: True,
        )[0]
        assert "causal_context" not in source_diagnostics(
            "", protected, tmp_path, **opts, path_allowed=scope,
        )[0]
        checkout = "checkout.py:3:5: error: invalid data"
        unrestricted = source_diagnostics("", checkout, tmp_path, **opts, path_allowed=lambda _: True)
        paths = {hint["file"] for hint in unrestricted[0]["causal_context"]["inferred_calls"]}
        assert "Secrets/private.py" in paths
        scoped = source_diagnostics("", checkout, tmp_path, **opts, path_allowed=scope)
        assert {hint["file"] for hint in scoped[0]["causal_context"]["inferred_calls"]} == {
            "tests/test_customer.py"
        }


def test_diagnostic_read_policy_never_treats_ask_as_allow(tmp_path):
    context = ExecutionSecurityContext(
        workspace_id="ws", conversation_id="conv", turn_id="turn", origin="MODEL",
        principal_type="USER", principal_id="user", trace_id="trace",
        capabilities=frozenset({CAP_REPO_READ}),
    )
    registry = SimpleNamespace(
        root_path=tmp_path, policy=SimpleNamespace(evaluate_tool=lambda *args, **kwargs: "ASK"),
    )
    assert not diagnostic_read_scope(registry, context)("calculation.py")
    assert diagnostic_read_scope(registry, replace(context, capabilities=frozenset())) is None
