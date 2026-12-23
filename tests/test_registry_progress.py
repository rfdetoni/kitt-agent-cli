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
