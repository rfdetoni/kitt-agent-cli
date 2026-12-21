from __future__ import annotations

from types import SimpleNamespace

import pytest

from kitt.core.autonomy_policy import AutonomyPolicy
from kitt.core.turn_events import ToolCompleted, TurnBlocked
from kitt.domain.providers import ShellResponse
from kitt.domain.tool_protocol import repair_trailing_frame_comma
from kitt.security.capabilities import CAP_PROCESS_RUN, CAP_REPO_READ
from kitt.security.context import ExecutionSecurityContext
from kitt.tools.registry import ToolRegistry
from kitt.validation.process_diagnostics import source_diagnostics
from tests.test_shell_wire import Client, run_turn, shell_execution


class ProcessResult(SimpleNamespace):
    def __init__(self, code=0, stdout="", *, strong=True):
        super().__init__(
            stdout=stdout, stderr="", returncode=code,
            timed_out=False, cancelled=False, truncated=False,
            stdout_total_bytes=len(stdout.encode()), stderr_total_bytes=0,
            sandbox_profile="workspace-write", sandbox_backend="bubblewrap",
            sandbox_strong=strong, sandbox_network_isolated=True,
        )


def _principal(registry, *, capabilities, path_scope=None):
    return ExecutionSecurityContext(
        workspace_id=registry.workspace_id, conversation_id="conv",
        turn_id="project-turn", origin="MODEL", principal_type="USER",
        principal_id="fixture", capabilities=frozenset(capabilities),
        trace_id="project-test", path_scope=path_scope,
    )


def _runtime_call(registry, operation, arguments, *, capabilities=(CAP_PROCESS_RUN,), path_scope=None):
    security = _principal(registry, capabilities=capabilities, path_scope=path_scope)
    return registry.execute_tool(
        "kitt_runtime", {"operation": operation, "arguments": arguments},
        turn_id=security.turn_id, conversation_id=security.conversation_id,
        workspace_id=security.workspace_id, enabled_tools=["kitt_runtime"],
        origin="MODEL", security_context=security,
    )


def test_project_gate_uses_exact_argv_and_requires_isolated_host_receipt(tmp_path, monkeypatch):
    (tmp_path / "pom.xml").write_text("<project/>")
    registry = ToolRegistry(str(tmp_path))
    registry.policy.autonomy = AutonomyPolicy.preset("autonomous")
    monkeypatch.setattr(registry.policy, "evaluate_tool", lambda *a, **k: "ALLOW")
    calls = []
    response = ProcessResult()

    def run(argv, **options):
        calls.append((argv, options))
        return response

    monkeypatch.setattr(registry.process_runner, "run", run)
    try:
        assert not _runtime_call(registry, "project.build", {"argv": ["sh", "-c", "echo ok"]}).success
        assert not _runtime_call(registry, "project.build", {}, capabilities=(CAP_REPO_READ,)).success
        assert not _runtime_call(registry, "project.test", {}, path_scope=frozenset({"src"})).success
        assert not calls
        result = _runtime_call(registry, "project.build", {})
        assert result.success, result.error
        argv, options = calls[-1]
        assert argv == ["mvn", "-o", "-q", "-DskipTests", "compile"]
        assert options["sandbox_profile"] == "workspace-write"
        assert options["require_strong_sandbox"] and options["prefer_docker_toolchain"]
        assert options["preinstalled_toolchain_only"]
        receipt = result.metadata["project_verification"]
        assert receipt["state"] == "OUTCOME_SUPPORTED"
        assert receipt["source"] == "registered_project_gate"
        response.sandbox_strong = False
        fake = _runtime_call(registry, "project.test", {})
        assert not fake.success and fake.metadata["project_verification"]["state"] == "UNOBSERVED"
    finally:
        registry.close()


def test_policy_compares_concrete_project_argv_before_dispatch(tmp_path, monkeypatch):
    (tmp_path / "pom.xml").write_text("<project/>")
    registry = ToolRegistry(str(tmp_path))
    observed = []

    def authorize(name, args, **kwargs):
        if name == "run_command":
            observed.append(args["argv"])
            return "DENY"
        return "ALLOW"

    monkeypatch.setattr(registry.policy, "evaluate_tool", authorize)
    monkeypatch.setattr(registry.process_runner, "run", lambda *a, **kw: pytest.fail("denied build ran"))
    try:
        result = _runtime_call(registry, "project.build", {})
        assert not result.success
        assert observed == [["mvn", "-o", "-q", "-DskipTests", "compile"]]
    finally:
        registry.close()


def test_compiler_diagnostics_cover_ts_gradle_pytest_and_ignore_out_of_workspace(tmp_path):
    log = "\n".join([
        "src/main.ts(9,2): error TS2322: incompatible types",
        "e: file://src/Main.kt:14:7 Unresolved reference",
        "tests/test_code.py:8: AssertionError: expected different output",
        "/private/not-allowed.java:3: error: private file",
    ])
    rows = source_diagnostics(log, "", tmp_path)
    assert [row["file"] for row in rows] == ["src/main.ts", "src/Main.kt", "tests/test_code.py"]
    assert [row["code"] for row in rows] == ["TS2322", None, "AssertionError"]


def test_only_one_lossless_repair_in_a_real_shell_turn(tmp_path, shell_execution):
    (tmp_path / "data.txt").write_text("hi")
    raw = '{"type":"shell","content":"cat data.txt",}'
    assert repair_trailing_frame_comma(raw) == '{"type":"shell","content":"cat data.txt"}'
    assert repair_trailing_frame_comma('{"type":"shell","type":"final","content":"oops",}') is None
    assert repair_trailing_frame_comma('{"type":"shell","content":"cat') is None

    class RawClient(Client):
        def chat_stream(self, messages, **kwargs):
            self.requests.append((list(messages), kwargs))
            yield next(self.responses)

    client = RawClient([ShellResponse(raw), ShellResponse(raw), ShellResponse('{"type":"final","content":"Done"}')])
    events = run_turn(tmp_path, client)
    assert len(client.requests) == 3
    assert len([event for event in events if isinstance(event, ToolCompleted)]) == 1
    assert any("Shell action rejected" in message["content"] for message in client.requests[2][0])
    assert not any(isinstance(event, TurnBlocked) for event in events)


def test_project_catalog_is_explicitly_opt_in_and_gives_exact_names(monkeypatch):
    from kitt.adapters.providers.constrained import action_envelope_schema
    from kitt.runtime.argument_contracts import lean_argument_guidance

    monkeypatch.delenv("KITT_PROJECT_TOOL_WIRE", raising=False)
    assert "project.test" not in action_envelope_schema()["properties"]["operation"]["enum"]
    assert "project.test" not in lean_argument_guidance()
    monkeypatch.setenv("KITT_PROJECT_TOOL_WIRE", "1")
    names = action_envelope_schema()["properties"]["operation"]["enum"]
    assert {"project.probe_env", "project.build", "project.test"} <= set(names)
    assert "project.test" in lean_argument_guidance()
