from types import SimpleNamespace

from kitt.core.autonomy_policy import AutonomyPolicy
from kitt.runtime.core_runtime import SafeRuntime
from kitt.tools.policy_engine import PolicyEngine


def test_autonomous_shell_commands_keep_input_validation():
    policy = PolicyEngine(autonomy=AutonomyPolicy.preset("autonomous"))
    for argv in (["bash", "-c", "echo ok | cat"], ["rm", "-rf", "build"]):
        assert policy.evaluate_tool("run_command", {"argv": argv}) == "ALLOW"
    assert policy.evaluate_tool("run_command", {"argv": ["bash", "\x00"]}) == "DENY"
    assert PolicyEngine(autonomy=AutonomyPolicy.preset("read_only")).evaluate_tool(
        "run_command", {"argv": ["bash", "-c", "true"]}
    ) == "DENY"
    assert PolicyEngine(autonomy=AutonomyPolicy.preset("supervised")).evaluate_tool(
        "run_command", {"argv": ["sh", "-c", "printf ok | cat"]}
    ) == "ASK"


def test_sandbox_output_is_optimized():
    result = SimpleNamespace(
        stdout="\n".join(f"line {i}" for i in range(300)), stderr="failure detail",
        returncode=1, timed_out=False, cancelled=False, truncated=False,
        sandbox_backend="test",
    )
    runner = SimpleNamespace(run=lambda *args, **kwargs: result)
    runtime = SimpleNamespace(
        registry=SimpleNamespace(process_runner=runner),
        autopilot_worktree=SimpleNamespace(current=lambda: None),
    )
    response = SafeRuntime._op_autonomous_sandbox_run(
        runtime, {"argv": ["example"]}, "turn", None,
    )
    assert response.data["truncated"]
    assert len(response.data["stdout"]) < len(result.stdout)
    assert response.data["stderr"] == "failure detail"
    assert response.data["returncode"] == 1
