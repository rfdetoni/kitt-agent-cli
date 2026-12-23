import json
import pytest

from kitt.domain.shell_facade import ShellFacadeError, parse_shell_action, parse_shell_response, shell_grammar
from kitt.domain.tool_protocol import format_tool_call_bridge, parse_tool_calls
from kitt.tools.process_runner import ProcessRunner
from tests.test_constrained_decoding import _Gbnf
from tests.test_shell_wire import shell_execution


def test_posix_script_survives_wire_and_executes(tmp_path):
    script = "VALUE=hello\nprintf '%s\\n' \"$VALUE\" | tr a-z A-Z > result\ncat result"
    assert _Gbnf(shell_grammar()).match(json.dumps({"type": "shell", "content": script}))
    action = parse_shell_action(script)
    bridge = format_tool_call_bridge("kitt_runtime", {
        "operation": action.operation, "arguments": action.arguments,
    }, "shell_1")
    calls = parse_tool_calls(bridge, explicit_only=True)
    assert calls[0][1]["arguments"]["argv"] == ["sh", "-c", script]
    result = ProcessRunner(str(tmp_path)).run(action.arguments["argv"])
    assert result.returncode == 0
    assert result.stdout == "HELLO\n"
    assert (tmp_path / "result").read_text() == "HELLO\n"


def test_shell_transport_and_final_framing():
    assert parse_shell_response('{"type":"final","content":"done"}') == "done"
    script = 'final_response "done"'
    assert parse_shell_response(json.dumps({"type": "shell", "content": script})).arguments["argv"][2] == script
    for raw in ('{"type":"shell","type":"final","content":"x"}',
                '{"type":"shell","content":"x","extra":true}',
                '{"type":"shell","content":"\\ud800"}'):
        with pytest.raises(ShellFacadeError):
            parse_shell_response(raw)
    assert parse_shell_action("cat <<'EOF'\na; b | c\nEOF").arguments["argv"][2].startswith("cat")
    for value in ("", "echo \x00", "echo \ud800", "x" * 65536):
        with pytest.raises(ShellFacadeError):
            parse_shell_action(value)


def test_shell_failure_retains_exit_status(tmp_path):
    action = parse_shell_action("printf problem >&2; exit 7")
    result = ProcessRunner(str(tmp_path)).run(action.arguments["argv"])
    assert result.returncode == 7
    assert result.stderr == "problem"


@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_nonpersistent_pipeline_preserves_failed_stage_and_output(tmp_path, shell):
    import shutil

    if shutil.which(shell) is None:
        pytest.skip(f"{shell} unavailable")
    runner = ProcessRunner(str(tmp_path))
    argv = [shell, "-c", "(printf 'npm error code EAI_AGAIN\\n' >&2; exit 7) 2>&1 | tail -20"]
    assert runner.run(argv).returncode == 7
    result = runner.run(argv)
    assert result.argv == argv
    assert result.stdout == "npm error code EAI_AGAIN\n"
    assert result.stderr == ""
    assert runner.run([shell, "-c", "printf 'one\\ntwo\\n' | head -1"]).stdout == "one\n"
    assert runner.run([shell, "-c", "printf 'one\\ntwo\\n' | head -1"]).returncode == 0
    assert runner.run([shell, "-c", "false | cat || printf recovered"]).stdout == "recovered"


def test_persistent_shell_keeps_state_per_conversation(tmp_path):
    from dataclasses import replace
    from kitt.runtime.process_lifecycle import ManagedProcessManager
    from kitt.security.capabilities import CAP_PROCESS_RUN
    from kitt.security.context import ExecutionSecurityContext
    from kitt.tools.registry import ToolRegistry

    registry = ToolRegistry(root_dir=str(tmp_path))
    manager = ManagedProcessManager(registry.process_runner, registry, workspace_id="ws")
    context = ExecutionSecurityContext.create_user_context(
        workspace_id="ws", conversation_id="one", turn_id="t1", capabilities={CAP_PROCESS_RUN})
    try:
        (tmp_path / "sub").mkdir()
        def run(script, ctx=context):
            return manager.run_shell(["sh", "-c", script], conversation_id=ctx.conversation_id,
                                     turn_id=ctx.turn_id, security_context=ctx,
                                     sandbox_profile="full-access", timeout_seconds=3)
        assert run("cd sub; VALUE=hello; greet() { printf '%s' \"$VALUE\"; }").returncode == 0
        later = context.with_turn("t2")
        result = run("greet; printf ' %s' \"${PWD##*/}\"", later)
        assert result.returncode == 0 and result.stdout == "hello sub"
        secret = "sk-1234567890abcdef123456"
        redacted = run("printf sk-123456; sleep 0.05; printf 7890abcdef123456", later)
        assert secret not in redacted.stdout
        private_process = manager._shell_sessions[("one", context.principal_type, context.principal_id)]
        with pytest.raises(PermissionError):
            manager.stdin(private_process, "printf bypass\n", security_context=later, turn_id="t2")
        with pytest.raises(PermissionError):
            manager.read(private_process, security_context=later)
        with pytest.raises(PermissionError):
            manager.signal(private_process, "TERM", security_context=later, turn_id="t2")
        other = ExecutionSecurityContext.create_user_context(
            workspace_id="ws", conversation_id="two", turn_id="t1", capabilities={CAP_PROCESS_RUN})
        assert run("printf '%s' \"${VALUE-unset}\"", other).stdout == "unset"
        assert run("exec > redirected.txt; printf first", other).returncode == 0
        assert run("printf second", other).returncode == 0
        assert (tmp_path / "redirected.txt").read_text() == "firstsecond"
        different_principal = replace(later, principal_id="different-user")
        assert run("printf '%s' \"${VALUE-unset}\"", different_principal).stdout == "unset"
        with pytest.raises(PermissionError):
            manager.read(private_process, security_context=different_principal, _private_shell=True)
        assert run("greet", later).stdout == "hello"
        # A tiny model may omit a filename or launch a command which reads
        # stdin. It must see EOF rather than block on the shell control pipe.
        result = run("cat", later)
        assert result.returncode == 0 and not result.timed_out and result.stdout == ""
        result = run("read unused", later)
        assert result.returncode == 1 and not result.timed_out
        # Explicit input, pipes, and parent shell state still work.
        assert run("cat <<'EOF'\nprovided input\nEOF", later).stdout == "provided input\n"
        assert run("printf pipe | cat", later).stdout == "pipe"
        failed_pipeline = run("(printf error >&2; exit 7) 2>&1 | tail -20", later)
        assert failed_pipeline.returncode == 7 and failed_pipeline.stdout == "error"
        assert run("printf ok | cat", later).returncode == 0
        # Disabling pipefail in an earlier frame cannot accidentally affect
        # the next pipeline's status.
        assert run("set +o pipefail", later).returncode == 0
        assert run("false | cat", later).returncode == 1
        assert run("false | cat || printf handled", later).stdout == "handled"
        assert run("printf 'one\\ntwo\\n' | head -1", later).stdout == "one\n"
        assert run("greet", later).stdout == "hello"
        assert run("exit 7", later).returncode == 7
        assert run("printf '%s' \"${VALUE-unset}\"", later).stdout == "unset"
        timed = manager.run_shell(["sh", "-c", "sleep 10"], conversation_id="one",
                                  turn_id="t2", security_context=later,
                                  sandbox_profile="full-access", timeout_seconds=1)
        assert timed.timed_out and timed.returncode != 0
        assert run("printf recovered", later).stdout == "recovered"
        from threading import Timer
        from kitt.core.cancellation import CancellationToken

        token = CancellationToken()
        timer = Timer(0.1, token.cancel)
        timer.start()
        try:
            cancelled = manager.run_shell(
                ["sh", "-c", "sleep 10"], conversation_id="one", turn_id="t2",
                security_context=later, sandbox_profile="full-access",
                timeout_seconds=3, cancellation=token,
            )
            assert cancelled.cancelled and not cancelled.timed_out and cancelled.returncode != 0
        finally:
            timer.cancel()
            timer.join()
        assert run("printf recovered-again", later).stdout == "recovered-again"
    finally:
        manager.close()
        registry.close()


def test_shell_wait_respects_timeout(tmp_path):
    import threading
    import time
    from kitt.runtime.process_lifecycle import ManagedProcessManager
    from kitt.security.capabilities import CAP_PROCESS_RUN
    from kitt.security.context import ExecutionSecurityContext
    from kitt.tools.registry import ToolRegistry

    registry = ToolRegistry(root_dir=str(tmp_path))
    manager = ManagedProcessManager(registry.process_runner, registry, workspace_id="ws")
    context = ExecutionSecurityContext.create_user_context(
        workspace_id="ws", conversation_id="conv", turn_id="t1", capabilities={CAP_PROCESS_RUN})
    lock = manager._shell_locks.setdefault("conv", threading.Lock())
    lock.acquire()
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="wait timed out"):
            manager.run_shell(["sh", "-c", "true"], conversation_id="conv", turn_id="t1",
                              security_context=context, sandbox_profile="full-access", timeout_seconds=1)
        assert time.monotonic() - started < 3
    finally:
        lock.release()
        manager.close()
        registry.close()


def test_worktree_shell_is_closed_on_abandon(tmp_path):
    from kitt.runtime.process_lifecycle import ManagedProcessManager
    from kitt.security.capabilities import CAP_PROCESS_RUN
    from kitt.security.context import ExecutionSecurityContext
    from kitt.tools.registry import ToolRegistry

    registry = ToolRegistry(root_dir=str(tmp_path))
    manager = ManagedProcessManager(registry.process_runner, registry, workspace_id="ws")
    worktree = tmp_path / "task"
    worktree.mkdir()
    context = ExecutionSecurityContext.create_user_context(
        workspace_id="ws", conversation_id="conv", turn_id="t1", capabilities={CAP_PROCESS_RUN})
    try:
        child = manager.for_worktree(worktree)
        result = child.run_shell(["sh", "-c", "VALUE=task; printf ready"], conversation_id="conv",
                                 turn_id="t1", security_context=context, sandbox_profile="full-access")
        assert result.stdout == "ready"
        process = child._get(child._shell_sessions[("conv", context.principal_type, context.principal_id)]).process
        manager.close_worktree(worktree)
        assert process.poll() is not None
        with pytest.raises(RuntimeError, match="being abandoned"):
            manager.for_worktree(worktree)
    finally:
        manager.close()
        registry.close()


def test_empty_process_arguments_survive_validation_and_execution(tmp_path):
    from kitt.core.autonomy_policy import AutonomyPolicy
    from kitt.tools.policy_engine import PolicyEngine

    argv = ["printf", "[%s]", ""]
    engine = PolicyEngine(autonomy=AutonomyPolicy.preset("autonomous"))
    assert engine.evaluate_tool("run_command", {"argv": argv}) == "ALLOW"
    result = ProcessRunner(str(tmp_path)).run(argv)
    assert result.returncode == 0 and result.stdout == "[]"
    assert engine.evaluate_argv(["printf", "bad\x00argument"]) == "DENY"


def test_shell_role_never_overrides_explicit_or_read_only_modes():
    from types import SimpleNamespace
    from kitt.core.roles import resolve_agent_role
    from kitt.core.turn_command import TurnCommand
    from kitt_protocol import AgentRole

    task = SimpleNamespace(intent="ASK")
    assert resolve_agent_role(TurnCommand("c", "read"), task, shell_process=True).role == AgentRole.IMPLEMENT
    assert resolve_agent_role(TurnCommand("c", "read", mode="ask"), task, shell_process=True).role == AgentRole.DISCOVER
    assert resolve_agent_role(TurnCommand("c", "plan", mode="plan"), task, shell_process=True).role == AgentRole.ARCHITECT
    assert resolve_agent_role(TurnCommand("c", "read", agent_role=AgentRole.DISCOVER), task, shell_process=True).role == AgentRole.DISCOVER


def test_shell_turn_dispatches_script(tmp_path, shell_execution):
    from kitt.core.turn_events import ToolCompleted
    from kitt.domain.providers import ShellResponse
    from tests.test_shell_wire import Client, run_turn
    client = Client([
        ShellResponse("printf hello | tr a-z A-Z > result; cat result"),
        ShellResponse('final_response "Done."'),
    ])
    events = run_turn(tmp_path, client, prompt="Create result using shell.")
    results = [event for event in events if isinstance(event, ToolCompleted)]
    assert results, str(client.requests[1][0][-3:])
    result = results[0]
    assert result.success
    assert (tmp_path / "result").read_text() == "HELLO"
    assert any("HELLO" in message["content"] for message in client.requests[1][0])


@pytest.mark.parametrize("network_enabled", [True, False])
def test_shell_state_survives_multiple_turns(tmp_path, shell_execution, monkeypatch, network_enabled):
    monkeypatch.setenv("KITT_AUTOPILOT_DELEGATE_NETWORK", "true" if network_enabled else "false")
    from kitt.composition.turn import build_turn_processor
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.core.turn_command import TurnCommand
    from kitt.domain.providers import ShellResponse
    from kitt.runtime.process_lifecycle import ManagedProcessManager
    from tests.test_shell_wire import Client

    (tmp_path / "sub").mkdir()
    client = Client([
        ShellResponse("cd sub; GREETING=hello; greet() { printf '%s' \"$GREETING\"; }"),
        ShellResponse('final_response "first"'),
        ShellResponse("greet > state.txt"),
        ShellResponse('final_response "second"'),
    ])
    processor = build_turn_processor(root_dir=str(tmp_path), execution_client=client,
                                    config=RuntimeConfig(history_enabled=False, persistence_enabled=False, semantic_mode="local"))
    processor.registry.process_manager = ManagedProcessManager(
        processor.registry.process_runner, processor.registry, workspace_id=processor.workspace_id)
    sandbox = processor.registry.process_runner.sandbox
    plan = sandbox.plan
    shell_launches = []

    def record_plan(argv, cwd, **kwargs):
        if argv == ["sh"]:
            shell_launches.append((kwargs.get("profile"), bool(kwargs.get("preinstalled_toolchain_only"))))
        return plan(argv, cwd, **kwargs)

    monkeypatch.setattr(sandbox, "plan", record_plan)
    try:
        for profile in processor.router.config.profiles.values():
            profile.wire_format = "shell"
            profile.backend = "rustingstrata"
            profile.supports_grammar = True
        list(processor.run_turn(TurnCommand("conv", "Create a file using shell.", turn_id="t1", no_history=True)))
        list(processor.run_turn(TurnCommand("conv", "Create a file using shell.", turn_id="t2", no_history=True)))
        assert (tmp_path / "sub" / "state.txt").read_text() == "hello"
        assert shell_launches == [
            ("workspace-write+network" if network_enabled else "workspace-write", not network_enabled)
        ]  # one retained worker; the offline profile cannot pull an image
    finally:
        processor.close()
        processor.registry.close()


def test_pipeline_shell_falls_back_to_posix_bash_or_reports_unavailable(tmp_path):
    import subprocess
    from pathlib import Path
    from kitt.security.execution_sandbox import shell_pipeline_argv

    missing_capability = "if (set -o pipefail) >/dev/null 2>&1; then"
    argv = shell_pipeline_argv(["sh", "-c", "(exit 7) | cat"])
    # Simulate older /bin/sh on hosts whose current sh supports pipefail.
    # The alternate interpreter and command are still real processes.
    launcher = argv[2].replace(missing_capability, "if false; then", 1)
    if any(Path(candidate).is_file() for candidate in ("/bin/bash", "/usr/bin/bash")):
        result = subprocess.run([*argv[:2], launcher, *argv[3:]], cwd=tmp_path,
                                capture_output=True, timeout=5)
        assert result.returncode == 7
    unavailable = launcher.replace("/bin/bash /usr/bin/bash", "/nonexistent-kitt-test-shell")
    command = "touch should-not-run | cat"
    script = [*argv[:2], unavailable, "sh", "-c", command]
    result = subprocess.run(script, cwd=tmp_path, capture_output=True, timeout=5)
    assert result.returncode == 125
    assert b"lacks pipefail" in result.stderr
    assert not (tmp_path / "should-not-run").exists()
    # A worker without either capable shell can still run ordinary commands.
    script[-1] = "printf ok"
    result = subprocess.run(script, cwd=tmp_path, capture_output=True, timeout=5)
    assert result.returncode == 0 and result.stdout == b"ok"
