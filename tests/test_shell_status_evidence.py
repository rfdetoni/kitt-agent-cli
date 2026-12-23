"""Regression for masked package manager failures without rewriting model scripts."""
from __future__ import annotations

import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from kitt.core.turn_tool_helpers import (
    _blocked_environment_reason,
    _canonical_tool_args,
    _remember_environment_blocker,
)
from kitt.domain.shell_facade import unconfirmed_command_status
from kitt.domain.toolchain_recovery import classify_toolchain_failure, environment_retry_identity, recovery_recipe
from kitt.runtime.core_runtime import SafeRuntime
from kitt.security.execution_sandbox import shell_pipeline_argv
from kitt.tools.handlers import ToolContext
from kitt.tools.handlers.system import RunCommandHandler
from kitt.tools.process_runner import ProcessResult

COMMAND = "npm install -g @angular/cli@21 --no-audit --no-fund 2>&1 | tail -30; echo EXIT:$?"
OFFLINE = (
    "npm error code ENOTCACHED\n"
    "npm error request to https://registry.npmjs.org/@angular%2fcli failed: "
    "cache mode is 'only-if-cached' but no cached response is available.\n"
    "npm error A complete log of this run can be found in: /work/cache/_logs/debug-0.log\n"
    "EXIT:1\n"
)
DNS = (
    "npm error code EAI_AGAIN\nnpm error syscall getaddrinfo\nnpm error errno EAI_AGAIN\n"
    "npm error request to https://registry.npmjs.org/@angular%2fcli failed, "
    "reason: getaddrinfo EAI_AGAIN registry.npmjs.org\n"
    "EXIT:1\n"
)


def invoke(argv, output, *, returncode=0, legacy=False, isolated=True):
    calls = []

    def run(effective, **options):
        calls.append(effective)
        return ProcessResult(list(effective), returncode, output, "", 1,
                             sandbox_profile="workspace-write", sandbox_backend="bubblewrap",
                             sandbox_strong=True, sandbox_network_isolated=isolated)

    registry = SimpleNamespace(process_runner=SimpleNamespace(run=run), _process_runner=None)
    if legacy:
        result = RunCommandHandler().execute(
            {"argv": argv}, ToolContext(registry=registry, turn_id="turn", conversation_id="conv", workspace_id="ws", origin="MODEL"),
        )
    else:
        runtime = SimpleNamespace(registry=registry, autopilot_worktree=SimpleNamespace(current=lambda: None))
        result = SafeRuntime._op_autonomous_sandbox_run(runtime, {"argv": argv}, "turn", None)
    assert calls == [argv], "host must not rewrite or replay the shell script"
    return result


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("output", [OFFLINE, DNS])
def test_actual_masked_npm_log_is_failure_not_success(output, legacy):
    argv = ["sh", "-c", COMMAND]
    result = invoke(argv, output, legacy=legacy)
    assert not result.success
    assert result.metadata["returncode"] == 0  # real outer shell result, not invented code
    assert result.metadata["command_status_confirmed"] is False
    assert result.metadata["failure_kind"] == "NPM_DEPENDENCIES_UNAVAILABLE"
    assert result.metadata["retry_same_command"] is False
    assert "offline worker" in result.error
    captured = result.output if legacy else result.data["stdout"]
    assert "npm error code" in captured and "EXIT:1" in captured


@pytest.mark.parametrize("script,log,kind", [
    ("mvn test 2>&1 | tail -20; echo EXIT:$?", "Could not resolve dependencies in offline mode", "MAVEN_DEPENDENCIES_UNAVAILABLE"),
    ("gradle build | tail -n 20; echo EXIT:$?", "No cached version of abc available for offline mode", "GRADLE_DEPENDENCIES_UNAVAILABLE"),
    ("cargo fetch --locked | tail; echo EXIT:$?", "no matching package named foo found; you are using offline mode", "CARGO_DEPENDENCIES_UNAVAILABLE"),
    ("uv sync --offline | tail -10; echo EXIT:$?", "wheel was not found in the cache and networking was disabled", "PYTHON_DEPENDENCIES_UNAVAILABLE"),
    ("go mod download | tail -20; echo EXIT:$?", "module lookup disabled by GOPROXY=off", "GO_DEPENDENCIES_UNAVAILABLE"),
    ("dotnet restore | tail -20; echo EXIT:$?", "error NETSDK1004: Assets file not found", "DOTNET_DEPENDENCIES_UNAVAILABLE"),
])
def test_masked_known_toolchain_resolver_failure(script, log, kind):
    argv = ["sh", "-c", script]
    result = invoke(argv, log + "\nEXIT:1\n")
    assert not result.success
    assert result.metadata["failure_kind"] == kind
    assert result.metadata["returncode"] == 0


def test_masked_status_never_guesses_exit_code_or_reads_error_text_as_command():
    result = invoke(["sh", "-c", "npm install foo; echo done"], "done\n")
    assert not result.success and result.metadata["failure_kind"] == "TOOLCHAIN_STATUS_UNCONFIRMED"
    for script in ("cat old-npm.log", 'echo "npm install foo" | cat',
                   "cat > report <<'EOF'\nnpm install foo\nEOF", "npm config list; echo done"):
        argv = ["sh", "-c", script]
        assert unconfirmed_command_status(argv) is None
        assert classify_toolchain_failure(argv, OFFLINE, network_isolated=True, returncode=0) is None
        assert invoke(argv, OFFLINE).success
    # A normal, directly observed zero exit code is trusted even if the
    # project's command prints historical errors (e.g. a test fixture).
    assert invoke(["npm", "test"], OFFLINE).success


def test_status_echo_diagnostic_does_not_enable_recovery_recipe_or_changed_options():
    argv = ["sh", "-c", "mvn test 2>&1 | tail -20; echo EXIT:$?"]
    assert recovery_recipe(argv, is_regular={"pom.xml"}.__contains__) is None
    first = ["sh", "-c", COMMAND]
    retry = ["sh", "-c", COMMAND.replace(" 2>&1", " --prefer-online --no-offline 2>&1").replace("tail -30", "tail -80")]
    assert environment_retry_identity(first) == environment_retry_identity(retry)
    assert environment_retry_identity(first) != environment_retry_identity(["npm", "install", "-g", "@angular/cli@22"])
    assert environment_retry_identity(first) != environment_retry_identity(["npm", "install", "-g", "@angular/cli@21", "--cache=/other"])


def test_one_offline_failure_blocks_equivalent_status_echo_retry():
    def action(script, **kw):
        args = {"operation": "process.run", "arguments": {
            "argv": ["sh", "-c", script], "shell_session": True, **kw,
        }}
        return args, _canonical_tool_args({"name": "kitt_runtime", "arguments": args})

    first, exact = action(COMMAND)
    result = invoke(["sh", "-c", COMMAND], OFFLINE)
    blocked = {}
    _remember_environment_blocker(blocked, "kitt_runtime", first, exact, result.error, result.metadata)
    retry, key = action(COMMAND.replace(" 2>&1", " --prefer-online --no-offline 2>&1").replace("tail -30", "tail -80"))
    assert _blocked_environment_reason(blocked, "kitt_runtime", retry, key) == result.error
    changed, key = action(COMMAND.replace("@21", "@22"))
    assert _blocked_environment_reason(blocked, "kitt_runtime", changed, key) is None
    authorized, key = action(COMMAND, network=True)
    assert _blocked_environment_reason(blocked, "kitt_runtime", authorized, key) is None


@pytest.mark.skipif(os.name != "posix" or not shutil.which("npm") or not shutil.which("bash"),
                    reason="local POSIX shell and npm required")
def test_real_offline_npm_shell_exit_echo_cannot_mask_failure(tmp_path):
    from kitt.security.toolchain_profile import sanitize_toolchain_environment

    env = dict(os.environ)
    sanitize_toolchain_environment(env)
    env.update(HOME=str(tmp_path), npm_config_cache=str(tmp_path / "cache"),
               npm_config_prefix=str(tmp_path / "prefix"), npm_config_offline="true",
               npm_config_userconfig="/dev/null", npm_config_globalconfig="/dev/null/kitt")
    argv = ["sh", "-c", "npm install -g kitt-test-invalid-package-2938@1 --offline --ignore-scripts "
            "--no-audit --no-fund 2>&1 | tail -30; echo EXIT:$?"]
    real = subprocess.run(shell_pipeline_argv(argv), cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=15, check=False)
    assert real.returncode == 0
    assert "EXIT:1" in real.stdout and "ENOTCACHED" in real.stdout
    result = invoke(argv, real.stdout)
    assert not result.success and result.metadata["failure_kind"] == "NPM_DEPENDENCIES_UNAVAILABLE"
    assert real.stdout.rstrip() in result.data["stdout"]


def test_failed_posix_pipestatus_syntax_gets_actionable_hint():
    argv = ["sh", "-c", "echo '---'; npm install -g @angular/cli@21 2>&1 | tail -40; echo EXIT:${PIPESTATUS[0]}"]
    result = invoke(argv, OFFLINE + "sh: 1: Bad substitution", returncode=2)
    assert not result.success
    assert result.metadata["failure_kind"] == "SHELL_STATUS_SYNTAX_UNSUPPORTED"
    assert result.metadata["retry_same_command"] is False
    assert "POSIX sh" in result.error
    assert result.data["returncode"] == 2


def test_diagnostic_retry_identity_retains_unknown_option_values():
    first = ["sh", "-c", "npm install -g @angular/cli@21 --cache /tmp/one 2>&1 | tail -20; echo EXIT:$?"]
    changed_tail = ["sh", "-c", first[2].replace("tail -20", "tail -80")]
    changed_cache = ["sh", "-c", first[2].replace("/tmp/one", "/tmp/two")]
    assert environment_retry_identity(first) == environment_retry_identity(changed_tail)
    assert environment_retry_identity(first) != environment_retry_identity(changed_cache)
