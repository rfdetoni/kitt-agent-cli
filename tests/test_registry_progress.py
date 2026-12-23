"""Registry metadata progress never grants process or network permissions."""
from __future__ import annotations

import json

import pytest

from kitt.core.progress_tracker import CrossTurnProgress
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_tool_helpers import (
    _cross_turn_stalled, _is_environment_discovery, _observational_fingerprint,
    _registry_version_feedback, _tool_failure_error_fingerprint, _tool_stall_fingerprint,
    is_read_only_tool_call, rescue_effect_signature,
)
from kitt.domain.registry_observation import missing_npm_version, registry_progress_key, registry_queries
from kitt.domain.shell_facade import is_readonly_shell_script
from kitt.tools.models import ToolResult


def args(command):
    return {"operation": "process.run", "arguments": {"argv": ["sh", "-c", command], "shell_session": True}}


@pytest.mark.parametrize("command", [
    "npm view @angular/core@21.2.28 peerDependencies 2>&1; echo '---'; npm info @angular/cli version | head -5",
    "npm show @angular/core@21 version && npm view typescript version",
    "npm view foo versions --json", "pip index versions pydantic",
    "python3 -m pip index versions pydantic --pre", "cargo search serde --limit 10",
    "cargo info serde@1.0.0", "go list -m -versions github.com/google/uuid", "npm view foo version;",
])
def test_metadata_queries_are_observational_only(command):
    a = args(command)
    assert registry_queries(a["arguments"]["argv"])
    assert is_readonly_shell_script(command, for_progress=True)
    assert not is_readonly_shell_script(command)
    assert not is_read_only_tool_call("kitt_runtime", a)
    assert rescue_effect_signature("kitt_runtime", a) is not None
    assert _is_environment_discovery("process.run", a)
    assert _observational_fingerprint("kitt_runtime", a, "metadata") is not None


@pytest.mark.parametrize("command", [
    "npm install foo", "npm exec foo", "npm view foo version > package.json",
    "npm view foo version && touch file", "npm view $(whoami) version", "npm view foo@file:../bar",
    "npm view foo --registry=https://other.example", "npm view foo --userconfig=arbitrary",
    "npm view foo version | tee out", "npm view foo version | head --bytes=5",
    "echo fake; npm view foo version", "npm view foo version; echo 'EXIT:$?'",
    "cargo install serde", "go list -m -versions github.com/google/uuid; go get foo",
    "pip index versions pydantic --index-url=https://other.example",
])
def test_unknown_and_mutating_commands_are_not_registry_progress(command):
    assert registry_queries(["sh", "-c", command]) is None


def failure(version, package="@angular/core", *, code="E404", no_match=True):
    detail = (f"npm error code {code}\nnpm error 404 No match found for version {version}\n"
              if no_match else f"npm error code {code}\n")
    detail += f"npm error 404 The requested resource '{package}@{version}' could not be found or you do not have permission to access it.\n"
    return json.dumps({"stdout": "", "stderr": detail, "returncode": 1})


def test_version_not_found_grouping_requires_exact_registry_version_receipt():
    a = args("npm view @angular/core@21.2.34 peerDependencies && npm view @angular/cli@21.2.34 peerDependencies")
    b = args("npm view @angular/core@21.2.33 peerDependencies")
    other = args("npm view @angular/cli@21.2.33 peerDependencies")
    fa, fb = failure("21.2.34"), failure("21.2.33")
    assert missing_npm_version(a["arguments"]["argv"], fa).package == "@angular/core"
    assert missing_npm_version(a["arguments"]["argv"], failure("21.2.34", "other")) is None
    assert missing_npm_version(a["arguments"]["argv"], failure("21.2.34", code="E401")) is None
    assert missing_npm_version(a["arguments"]["argv"], failure("21.2.34", no_match=False)) is None
    def fp(tool_args, output):
        return _tool_failure_error_fingerprint("kitt_runtime", tool_args, error="sandbox failed", output=output)
    assert fp(a, fa) == fp(b, fb)
    assert fp(a, fa) != fp(other, failure("21.2.33", "@angular/cli"))
    assert fp(a, fa) != fp(a, failure("21.2.34", no_match=False))
    hint = _registry_version_feedback("kitt_runtime", a, fa)
    assert "npm view @angular/core@21 version --json" in hint and "instead of substituting" in hint


def test_metadata_batches_cross_checkpoint_are_stalled_until_new_evidence():
    command = "npm view @angular/animations@21.2.28 peerDependenciesMeta 2>&1; echo '---'; npm view @angular/core@21.2.28 peerDependenciesMeta 2>&1 | head -5"
    a = args(command)
    equivalent = args("npm info @angular/animations@21.2.28 peerDependenciesMeta; npm show @angular/core@21.2.28 peerDependenciesMeta")
    assert registry_progress_key(a["arguments"]["argv"]) == registry_progress_key(equivalent["arguments"]["argv"])
    history = CrossTurnProgress()
    outcome = ToolResult(success=True, output="same observed metadata")
    for turn in ("first", "first", "second"):
        cmd = TurnCommand("conv", "create project", turn_id=turn, progress_history=history)
        selected = equivalent if turn == "second" else a
        fingerprint = _tool_stall_fingerprint("kitt_runtime", selected, success=True, output=outcome.output, error=None)
        assert _cross_turn_stalled(cmd, "kitt_runtime", selected, turn, outcome, fingerprint) == (turn == "second")
    history.observe("second", "edit", None, None)
    cmd = TurnCommand("conv", "create project", turn_id="third", progress_history=history)
    fp = _tool_stall_fingerprint("kitt_runtime", a, success=True, output=outcome.output, error=None)
    assert not _cross_turn_stalled(cmd, "kitt_runtime", a, "new", outcome, fp)


def test_new_version_evidence_refreshes_only_the_matching_negative_group():
    history = CrossTurnProgress()
    def observe(command, payload, ok, turn):
        tool_args = args(command)
        result = ToolResult(success=ok, output=payload, error=None if ok else "sandbox failed")
        cmd = TurnCommand("conv", "create project", turn_id=turn, progress_history=history)
        fp = _tool_stall_fingerprint("kitt_runtime", tool_args, success=ok, output=payload, error=result.error)
        return _cross_turn_stalled(cmd, "kitt_runtime", tool_args, turn, result, fp)

    assert not observe("npm view @angular/core@21.2.34 peerDependencies", failure("21.2.34"), False, "a")
    assert not observe("npm view @angular/core@21.2.33 peerDependencies", failure("21.2.33"), False, "a")
    evidence = json.dumps({"stdout": "21.2.28", "stderr": "", "returncode": 0})
    assert not observe("npm view @angular/core@21 version --json", evidence, True, "b")
    assert not observe("npm view @angular/core@21.2.28 peerDependencies", failure("21.2.28"), False, "b")
    # Replaying the same range output cannot reset a new negative streak.
    assert not observe("npm view @angular/core@21 version --json", evidence, True, "c")
    assert not observe("npm view @angular/core@21.2.27 peerDependencies", failure("21.2.27"), False, "c")
    assert observe("npm view @angular/core@21.2.26 peerDependencies", failure("21.2.26"), False, "c")


@pytest.mark.parametrize("command", [
    "node -v && npm -v && npm view @angular/core version",
    "which node npm npx && node --version && npm --version && npm view @angular/core@21 version --json | tail -5 && npm view typescript version --json | tail -5",
    "node -v && npm -v && npm view @angular/core version 2>/dev/null || true",
    "npm view @angular/core@21 version 2>/dev/null || npm view @angular/core version 2>/dev/null; npm view @angular/router version",
])
def test_real_mixed_metadata_calls_are_progress_only(command):
    a = args(command)
    argv = a["arguments"]["argv"]
    assert registry_queries(argv) is None  # not attributable single-query evidence
    assert registry_progress_key(argv)
    assert _is_environment_discovery("process.run", a)
    assert _observational_fingerprint("kitt_runtime", a, "metadata")
    assert not is_read_only_tool_call("kitt_runtime", a)
    assert rescue_effect_signature("kitt_runtime", a) is not None
    assert not is_readonly_shell_script(command)


def test_mixed_progress_preserves_query_fields_and_scope():
    def key(command):
        return registry_progress_key(args(command)["arguments"]["argv"])
    base = key("node -v; npm view @angular/core@21 version")
    assert base != key("node -v; npm view @angular/core@22 version")
    assert base != key("node -v; npm view @angular/core@21 peerDependencies")
    assert base != key("node -v; npm view @angular/core@21 version || true")
    assert base != key("npm view @angular/core@21 version")
    assert key("npm view @angular/core@21 version || npm install @angular/core") is None
    assert key("node -e 'doSomething()'; npm view @angular/core@21 version") is None
    assert key("node -v; npm view @angular/core@21 version > package.json") is None


_LOG_CREATION_QUERIES = (
    "node -v && npm -v && npm view @angular/core version",
    "npm view @angular/cli version && npm view @angular/core@22 version | tail -5",
    "npm view @angular/cli@22 version | tail -5",
    "npm view @angular/cli@22 version --json",
    "npm view @angular/core@22 version --json | tail -3 && npm view @angular/animations@22 version --json | tail -3",
    "npm view @angular/cli@22.3.2 version --json",
    "npm view @angular/cli@22.3.2 dependencies --json",
)


def _shell_registry_creation_trial(tmp_path, prompt, *, follow_checkpoint=False, queries=_LOG_CREATION_QUERIES):
    """Real shell-wire turn loop, deterministic model and registry fixtures."""
    from kitt.composition.turn import build_turn_processor
    from kitt.core.execution_request import ExecutionRequest
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.domain.entities import ModelProfile
    from kitt.domain.providers import ShellResponse
    from kitt.history.service import HistoryService
    from kitt.security.capabilities import CAP_REPO_WRITE
    from kitt.security.context import ExecutionSecurityContext

    history = HistoryService(str(tmp_path))
    conv = history.new_conversation()["id"]
    class FakeClient:
        # Same custom LAN OpenAI protocol as the user's captured profile;
        # progress behavior must work even if the name is not a local alias.
        profile = ModelProfile(
            backend="remoto", model="minicpm5-moe", protocol="openai-chat-completions",
            base_url="http://192.168.1.10:8080/v1", context_window=16384,
            supports_json=True, wire_format="shell",
        )
    processor = build_turn_processor(
        str(tmp_path), execution_client=FakeClient(), history_service=history,
        config=RuntimeConfig(history_enabled=False, persistence_enabled=False),
    )
    calls = []
    observed_checkpoint = []
    scaffold = """printf '%s' '{"name":"sample","dependencies":{"@angular/core":"^21.0.0"}}' > package.json"""
    try:
        def fake_stream(_client, messages, *_a, **_kw):
            hint = any("[KITT REGISTRY CHECKPOINT]" in str(m.get("content")) for m in messages)
            if follow_checkpoint and hint and scaffold not in calls:
                observed_checkpoint.append(hint)
                yield ShellResponse(json.dumps({"type": "shell", "content": scaffold})), None
            elif scaffold in calls or len(calls) >= len(queries):
                yield ShellResponse(json.dumps({"type": "final", "content": "Done."})), None
            else:
                yield ShellResponse(json.dumps({"type": "shell", "content": queries[len(calls)]})), None

        def fake_execute(_name, tool_args, **_kw):
            action = tool_args["arguments"]["argv"][2]
            calls.append(action)
            if action == scaffold:
                # The deterministic fixture executes only its own literal
                # workspace write; no real package registry or network.
                import subprocess
                subprocess.run(["sh", "-c", scaffold], cwd=tmp_path, check=True)
                return ToolResult(success=True, output=json.dumps({"stdout": "", "stderr": "", "returncode": 0}))
            return ToolResult(success=True, output=json.dumps({"stdout": "22.3.4\n21.2.28\n", "stderr": "", "returncode": 0}))

        processor._stream_execution_response = fake_stream
        processor.registry.execute_tool = fake_execute
        cmd = TurnCommand(conversation_id=conv, prompt=prompt)
        req = ExecutionRequest(system_prompt="sys", messages=[{"role": "user", "content": prompt}],
                               enabled_tools=["kitt_runtime"], tool_definitions=[], agent_route="code-generation")
        sec = ExecutionSecurityContext(
            workspace_id=processor.workspace_id, conversation_id=conv, turn_id=cmd.turn_id,
            origin="MODEL", principal_type="USER", principal_id="u1",
            capabilities=frozenset({CAP_REPO_WRITE}), trace_id="trace_registry",
        )
        events = [event for event, _, _ in processor._execute_tool_loop_core(
            cmd, req, FakeClient.profile, FakeClient(), processor.workspace_id, sec,
        ) if event is not None]
        return calls, events, observed_checkpoint
    finally:
        processor.close()
        processor.registry.close()
        history.close()


def test_registry_checkpoint_redirects_creation_to_real_workspace_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    calls, events, hint = _shell_registry_creation_trial(
        tmp_path, "crie um projeto Angular 21", follow_checkpoint=True,
    )
    assert hint == [True]
    assert len(calls) == 2  # one metadata probe, next productive manifest write
    assert json.loads((tmp_path / "package.json").read_text())["dependencies"] == {"@angular/core": "^21.0.0"}
    from kitt.core.turn_events import TurnBlocked
    assert not any(isinstance(event, TurnBlocked) for event in events)


def test_registry_creation_bound_blocks_stubborn_exploration_not_research(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    from kitt.core.turn_events import TurnBlocked
    creation = tmp_path / "create"
    creation.mkdir()
    repeats = (*_LOG_CREATION_QUERIES[:4], *_LOG_CREATION_QUERIES[:4])
    calls, events, _ = _shell_registry_creation_trial(
        creation, "crie um projeto Angular 21", queries=repeats,
    )
    assert len(calls) == 6
    assert any(isinstance(event, TurnBlocked) and "repeated registry metadata" in event.reason for event in events)
    assert not (creation / "package.json").exists()
    many_distinct = tmp_path / "distinct"
    many_distinct.mkdir()
    calls, events, _ = _shell_registry_creation_trial(many_distinct, "crie um projeto Angular 21")
    assert len(calls) == len(_LOG_CREATION_QUERIES)
    assert not any(isinstance(event, TurnBlocked) and "repeated registry metadata" in event.reason for event in events)
    research = tmp_path / "research"
    research.mkdir()
    calls, events, _ = _shell_registry_creation_trial(research, "liste as versões do Angular e suas dependências")
    assert len(calls) == len(_LOG_CREATION_QUERIES)
    assert not any(isinstance(event, TurnBlocked) for event in events)


def test_mixed_probe_no_longer_erases_registry_receipts_across_checkpoint():
    repeated = args("npm view @angular/build version 2>/dev/null | tail -3; npm view @angular-devkit/build-angular version 2>/dev/null | tail -3; npm view @angular/compiler-cli version 2>/dev/null | tail -3")
    probe = args("node -v && npm -v && npm view @angular/core version 2>/dev/null || true")
    first = CrossTurnProgress()
    receipt = ToolResult(success=True, output=json.dumps({"stdout": "22.3.2\n22.3.2\n22.3.4\n", "stderr": "", "returncode": 0}))

    def observe(history, turn, tool_args):
        cmd = TurnCommand("conv", "crie projeto", turn_id=turn, progress_history=history)
        outcome = _tool_stall_fingerprint(
            "kitt_runtime", tool_args, success=True, output=receipt.output, error=None,
        )
        return _cross_turn_stalled(cmd, "kitt_runtime", tool_args, turn, receipt, outcome)

    assert not observe(first, "first", repeated)
    assert not observe(first, "first", repeated)
    resumed = CrossTurnProgress(first.snapshot())
    assert not observe(resumed, "next", probe)
    assert observe(resumed, "next", repeated)
