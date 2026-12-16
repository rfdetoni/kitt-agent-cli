import json
import pytest

from kitt.domain.shell_facade import ShellFacadeError, parse_shell_action, parse_shell_response, shell_grammar
from kitt.domain.tool_protocol import format_tool_call_bridge, parse_tool_calls
from kitt.tools.process_runner import ProcessRunner
from tests.test_constrained_decoding import _Gbnf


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


def test_shell_turn_dispatches_script(tmp_path, monkeypatch):
    from kitt.core.turn_events import ToolCompleted
    from kitt.domain.providers import ShellResponse
    from kitt.core.autonomy_policy import AutonomyPolicy
    from kitt.security.execution_sandbox import ExecutionSandbox
    from kitt.tools.policy_engine import PolicyEngine
    from tests.test_shell_wire import Client, run_turn

    real_run = ProcessRunner.run

    def run_in_test_workspace(self, argv, **kwargs):
        kwargs["sandbox_profile"] = "full-access"
        kwargs["require_strong_sandbox"] = False
        kwargs["prefer_docker_toolchain"] = False
        return real_run(self, argv, **kwargs)

    monkeypatch.setattr(ExecutionSandbox, "is_strong_available", lambda *args: True)
    monkeypatch.setattr(ProcessRunner, "run", run_in_test_workspace)
    original_init = PolicyEngine.__init__

    def autonomous_policy(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.autonomy = AutonomyPolicy.preset("autonomous")

    monkeypatch.setattr(PolicyEngine, "__init__", autonomous_policy)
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
