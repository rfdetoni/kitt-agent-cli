"""Network defaults apply only to autonomous development turns."""
from kitt.security.capabilities import CAP_NETWORK_ACCESS, CAP_REPO_READ
from kitt.security.context import ExecutionSecurityContext


def test_operator_network_predelegation_is_root_only(monkeypatch):
    monkeypatch.setenv("KITT_AUTOPILOT_DELEGATE_NETWORK", "true")
    root = ExecutionSecurityContext.create_user_context(
        "w", "c", capabilities=[CAP_REPO_READ],
    )
    scoped = ExecutionSecurityContext.create_user_context(
        "w", "c", capabilities=[CAP_REPO_READ], path_scope=["src"],
    )
    assert CAP_NETWORK_ACCESS in root.capabilities
    assert CAP_NETWORK_ACCESS not in scoped.capabilities


def test_network_denied_without_operator_opt_in(monkeypatch):
    monkeypatch.delenv("KITT_AUTOPILOT_DELEGATE_NETWORK", raising=False)
    root = ExecutionSecurityContext.create_user_context(
        "w", "c", capabilities=[CAP_REPO_READ],
    )
    assert CAP_NETWORK_ACCESS not in root.capabilities


def test_autonomous_development_default_and_opt_out(monkeypatch):
    from types import SimpleNamespace
    from kitt.core.autonomy_policy import AutonomyPolicy
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_processor import TurnProcessor
    from kitt.security.capabilities import CAP_PROCESS_RUN, CAP_REPO_WRITE

    monkeypatch.delenv("KITT_AUTOPILOT_DELEGATE_NETWORK", raising=False)
    processor = object.__new__(TurnProcessor)
    processor._workspace_id = "w"
    processor.config = SimpleNamespace(privacy_mode="hybrid_redacted")
    processor.registry = SimpleNamespace(policy=SimpleNamespace(autonomy=AutonomyPolicy.preset("autonomous")))
    caps = [CAP_PROCESS_RUN, CAP_REPO_WRITE]
    cmd = TurnCommand("c", "Install project dependencies")
    assert CAP_NETWORK_ACCESS in processor._security_context_for_turn(cmd, caps).capabilities
    for mode in ("plan", "ask"):
        assert CAP_NETWORK_ACCESS not in processor._security_context_for_turn(TurnCommand("c", "read", mode=mode), caps).capabilities
    assert CAP_NETWORK_ACCESS not in processor._security_context_for_turn(cmd, [CAP_REPO_READ]).capabilities

    delegated = ExecutionSecurityContext.create_user_context("w", "c", capabilities=caps, path_scope=["src"])
    assert CAP_NETWORK_ACCESS not in processor._security_context_for_turn(
        TurnCommand("c", "edit", security_context=delegated), caps).capabilities
    processor.config.privacy_mode = "local_only"
    assert CAP_NETWORK_ACCESS not in processor._security_context_for_turn(cmd, caps).capabilities
    processor.config.privacy_mode = "hybrid_redacted"
    processor.config.autonomous_shell_network = False
    monkeypatch.setenv("KITT_AUTOPILOT_DELEGATE_NETWORK", "true")
    assert CAP_NETWORK_ACCESS not in processor._security_context_for_turn(cmd, caps).capabilities
    processor.config.autonomous_shell_network = True
    monkeypatch.delenv("KITT_AUTOPILOT_DELEGATE_NETWORK", raising=False)
    assert CAP_NETWORK_ACCESS not in processor._security_context_for_turn(
        TurnCommand("c", "test", harness_goal_trial=True), caps).capabilities
    processor.registry.policy.autonomy = AutonomyPolicy.preset("supervised")
    assert CAP_NETWORK_ACCESS not in processor._security_context_for_turn(cmd, caps).capabilities
    processor.registry.policy.autonomy = AutonomyPolicy.preset("autonomous")
    monkeypatch.setenv("KITT_AUTOPILOT_DELEGATE_NETWORK", "false")
    assert CAP_NETWORK_ACCESS not in processor._security_context_for_turn(cmd, caps).capabilities


def test_delegated_network_reaches_worker_without_model_argument(tmp_path, monkeypatch):
    from kitt.core.autonomy_policy import AutonomyPolicy
    from kitt.runtime.core_runtime import SafeRuntime
    from kitt.security.capabilities import CAP_PROCESS_RUN, CAP_REPO_WRITE
    from kitt.tools.process_runner import ProcessResult
    from kitt.tools.registry import ToolRegistry

    registry = ToolRegistry(str(tmp_path))
    registry.policy.autonomy = AutonomyPolicy.preset("autonomous")
    runtime = SafeRuntime(tmp_path, "w", "c", tool_registry=registry)
    monkeypatch.setattr(registry.process_runner.sandbox, "is_strong_available", lambda profile: True)
    profiles = []
    def run(argv, **kwargs):
        profile = kwargs["sandbox_profile"]
        assert kwargs["require_strong_sandbox"] is True
        profiles.append(profile)
        return ProcessResult(argv, 0, "ok", "", 1, sandbox_profile=profile,
                             sandbox_backend="fixture", sandbox_strong=True,
                             sandbox_network_isolated=profile == "workspace-write")
    monkeypatch.setattr(registry.process_runner, "run", run)
    try:
        ctx = ExecutionSecurityContext.create_user_context(
            "w", "c", capabilities=[CAP_PROCESS_RUN, CAP_REPO_WRITE, CAP_NETWORK_ACCESS])
        raw = {"argv": ["npm", "install", "some-package"]}
        for op, args in (("process.run", raw), ("sandbox.run", raw),
                         ("sandbox.run", {**raw, "network": False})):
            out = runtime.execute(op, args, security_context=ctx)
            assert out.success and not out.requires_approval, out.error
        assert profiles == ["workspace-write+network", "workspace-write+network", "workspace-write"]
        assert "network" not in raw  # original action identity remains unchanged
    finally:
        registry.close()
