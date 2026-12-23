"""Workspace toolchain settings are always synthesized, never imported from HOME."""

from __future__ import annotations

import errno
import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from kitt.core.execution_budget import ExecutionBudgetLedger
from kitt.domain.maven import maven_environment_blocker
from kitt.runtime.core_runtime import SafeRuntime
from kitt.security.execution_sandbox import ExecutionSandbox, SandboxUnavailable
from kitt.security.toolchain_profile import (
    GUEST_MAVEN_REPOSITORY,
    GUEST_MAVEN_SETTINGS,
    MavenSettingsPreparationDenied,
)
from kitt.tools.process_runner import sandbox_subprocess_env
from kitt_protocol import ExecutionBudget


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    root = tmp_path / "work space"
    root.mkdir()
    (root / "pom.xml").write_text("<project/>")
    home = tmp_path / "home"
    (home / ".m2").mkdir(parents=True)
    (home / ".m2" / "settings.xml").write_text("<settings>real home credentials</settings>")
    sb = ExecutionSandbox(root, auto_detect=False, home_dir=home)
    monkeypatch.setattr(sb, "_probe_bwrap", lambda **_: ("/usr/bin/bwrap", (0, 12, 0)))
    return root, sb


def test_compound_and_retained_shell_use_sealed_profile(workspace, monkeypatch):
    root, sandbox = workspace
    for name in ("build.gradle", "Cargo.toml", "package.json"):
        (root / name).touch()
    monkeypatch.setenv("MAVEN_ARGS", "-s /outside/credentials.xml")
    monkeypatch.setenv("JAVA_TOOL_OPTIONS", "-Duser.home=/outside")
    monkeypatch.setenv("NPM_CONFIG_USERCONFIG", "/outside/.npmrc")
    monkeypatch.setenv("GRADLE_OPTS", "-Dgradle.user.home=/outside")
    original = ["sh", "-c", "cd . && mvn -q compile 2>&1"]
    first = sandbox.plan(original, root, require_strong=True)
    next_shell = sandbox.plan(["sh"], root, require_strong=True)
    try:
        assert first.argv[-3:] == original  # No implicit command re-sequencing.
        checkpoint = root / ".kitt" / "toolchain" / "maven" / "settings.xml"
        assert checkpoint.read_text() == "<settings/>\n"
        assert stat.S_IMODE(checkpoint.stat().st_mode) == 0o600
        mtime = checkpoint.stat().st_mtime_ns
        assert "--unshare-net" in first.argv
        settings_source = Path(first.argv[first.argv.index(GUEST_MAVEN_SETTINGS) - 1])
        assert settings_source.read_text() == "<settings/>\n"
        assert str(settings_source.parent) not in [first.argv[i + 1] for i, part in enumerate(first.argv) if part == "--bind"]
        for plan in (first, next_shell):
            env = sandbox_subprocess_env(plan)
            assert env["MAVEN_SKIP_RC"] == "1"
            assert env["HOME"].startswith("/tmp/kitt-toolchain")
            assert env["MAVEN_ARGS"].startswith("-B -ntp")
            assert "-o" in env["MAVEN_ARGS"].split()
            assert GUEST_MAVEN_SETTINGS in env["MAVEN_ARGS"]
            assert GUEST_MAVEN_REPOSITORY in env["MAVEN_OPTS"]
            assert "JAVA_TOOL_OPTIONS" not in env and "GRADLE_OPTS" not in env
            assert "NPM_CONFIG_USERCONFIG" not in env
            assert env["npm_config_userconfig"] == "/tmp/kitt-toolchain-home/.npmrc"
            for key in ("npm_config_cache", "GRADLE_USER_HOME", "CARGO_HOME"):
                assert Path(env[key]).is_relative_to(root)
            assert (sandbox.home / ".m2" / "settings.xml").read_text() == "<settings>real home credentials</settings>"
        assert checkpoint.stat().st_mtime_ns == mtime
        assert all(str(sandbox.home) not in value for value in first.env_overrides.values())
    finally:
        sandbox.cleanup(first)
        sandbox.cleanup(next_shell)


def test_explicit_cache_is_not_duplicated_and_network_profile_is_not_offline(workspace):
    root, sandbox = workspace
    argv = ["mvn", "-Dmaven.repo.local=custom", "test"]
    plan = sandbox.plan(argv, root, profile="workspace-write+network", require_strong=True)
    try:
        assert plan.argv[-3:] == argv
        assert "-Dmaven.repo.local=" not in plan.env_overrides["MAVEN_ARGS"]
        assert not plan.network_isolated and "-o" not in plan.env_overrides["MAVEN_ARGS"].split()
    finally:
        sandbox.cleanup(plan)


def test_operator_can_only_provide_credential_free_https_mirrors(workspace):
    root, sandbox = workspace
    (root / ".kitt").mkdir()
    path = root / ".kitt" / "toolchain.json"
    mirror = {"id": "internal", "url": "https://mirror.example.invalid/maven", "mirror_of": "*"}
    path.write_text(json.dumps({"maven": {"mirrors": [mirror]}}))
    plan = sandbox.plan(["mvn", "compile"], root, require_strong=True)
    try:
        assert "<mirrorOf>*</mirrorOf>" in (root / ".kitt/toolchain/maven/settings.xml").read_text()
        assert all("mirror.example.invalid" not in argument for argument in plan.argv)
        mirror["url"] = "https://some-user:some-secret@mirror.example.invalid/maven"
        path.write_text(json.dumps({"maven": {"mirrors": [mirror]}}))
        with pytest.raises(SandboxUnavailable, match="without credentials") as denied:
            sandbox.plan(["mvn", "compile"], root, require_strong=True)
        assert "some-secret" not in str(denied.value)
    finally:
        sandbox.cleanup(plan)


def test_no_retry_from_process_output_and_combined_stdout_home_failure(workspace):
    root, sandbox = workspace
    runs = []

    def run(argv, **kwargs):
        runs.append(argv)
        return _result(1, "\x1b[31m[FATAL]\x1b[0m Non-readable settings ~/.m2/settings.xml (Permissão negada)")

    runtime = _runtime(root, sandbox, run)
    result = runtime._op_autonomous_sandbox_run({"argv": ["sh", "-c", "touch side-effect; mvn compile"]}, "turn", None)
    assert not result.success and result.data["returncode"] == 1
    assert result.metadata["failure_kind"] == "SANDBOX_HOME_CACHE_DENIED"
    assert result.metadata["retry_same_command"] is False
    assert "remediation_hint" in result.metadata
    assert "\x1b" not in result.data["stdout"]
    assert len(runs) == 1


def _result(returncode, stdout=""):
    return SimpleNamespace(
        returncode=returncode, stdout=stdout, stderr="", timed_out=False, cancelled=False,
        truncated=False, sandbox_backend="bubblewrap", sandbox_network_isolated=True,
    )


def _runtime(root, sandbox, run):
    wallet = ExecutionBudgetLedger(ExecutionBudget(max_tool_calls=8, max_duration_ms=5000, max_model_calls=8, max_input_tokens=8000, max_output_tokens=1000, max_total_tokens=9000, max_cost=1, max_subagents=0))
    registry = SimpleNamespace(process_runner=SimpleNamespace(run=run, sandbox=sandbox),
                               _processor=SimpleNamespace(execution_budgets={"turn": wallet}))
    return SafeRuntime(root, "ws", "conv", tool_registry=registry)


def test_pre_spawn_repair_is_charged_and_only_once(workspace):
    root, sandbox = workspace
    attempts = []

    def run(argv, **kwargs):
        ephemeral = kwargs.get("ephemeral_maven_settings", False)
        attempts.append(ephemeral)
        if not ephemeral:
            raise MavenSettingsPreparationDenied()
        return _result(0, "BUILD SUCCESS")

    runtime = _runtime(root, sandbox, run)
    args = {"argv": ["mvn", "compile"]}
    first = runtime._op_autonomous_sandbox_run(args, "turn", None)
    second = runtime._op_autonomous_sandbox_run(args, "turn", None)
    assert first.success and not second.success
    assert first.metadata["playbook_retry"]["initial_stage"] == "before_spawn"
    assert first.metadata["playbook_retry"]["returncode"] == 0
    assert second.metadata["failure_kind"] == "SANDBOX_HOME_CACHE_DENIED"
    assert attempts == [False, True, False]
    assert runtime.registry._processor.execution_budgets["turn"].tool_calls == 1


def test_materialization_error_is_a_host_failure_before_spawn(workspace, monkeypatch):
    root, sandbox = workspace

    def denied(*args, **kwargs):
        raise PermissionError(errno.EROFS, "fixture private state is read-only")

    monkeypatch.setattr("kitt.security.toolchain_profile._materialize_maven_settings", denied)
    with pytest.raises(MavenSettingsPreparationDenied):
        sandbox.plan(["mvn", "compile"], root, require_strong=True)
    plan = sandbox.plan(["mvn", "compile"], root, require_strong=True, ephemeral_maven_settings=True)
    try:
        assert "-s " + GUEST_MAVEN_SETTINGS in plan.env_overrides["MAVEN_ARGS"]
        assert not (root / ".kitt/toolchain/maven/settings.xml").exists()
    finally:
        sandbox.cleanup(plan)


def test_real_offline_maven_diagnostic_never_reports_success():
    kind, hint = maven_environment_blocker(
        "\x1b[31m[ERROR]\x1b[0m Maven could not resolve dependencies: in offline mode",
        network_isolated=True,
    )
    assert kind == "MAVEN_DEPENDENCIES_UNAVAILABLE"
    assert "approved network-enabled" in hint


def test_toolchain_originals_denied_via_tools_but_guest_receives_sanitized_copy(workspace):
    from kitt.runtime.safe_runtime import SafeRuntime as PublicRuntime
    from kitt.security.capabilities import CAP_REPO_READ, CAP_REPO_SEARCH, CAP_REPO_WRITE
    from kitt.security.workspace_fs import WorkspaceFileSystem
    from kitt.tools.registry import ToolRegistry

    root, sandbox = workspace
    (root / ".kitt").mkdir()
    config = root / ".kitt/toolchain.json"
    config.write_text(json.dumps(
        {"maven": {"mirrors": [{"id": "fixture", "url": "https://mirror.example.invalid", "mirror_of": "*"}]}}
    ))
    plan = sandbox.plan(["sh", "-c", "cd . && mvn compile"], root, require_strong=True)
    registry = ToolRegistry(str(root))
    runtime = PublicRuntime(root, "ws", "conv", tool_registry=registry)
    capabilities = {CAP_REPO_READ, CAP_REPO_SEARCH, CAP_REPO_WRITE}
    settings = root / ".kitt/toolchain/maven/settings.xml"
    try:
        cfg_index = plan.argv.index(str(config))
        assert plan.argv[cfg_index - 2:cfg_index] == ["--ro-bind", "/dev/null"]
        dir_index = plan.argv.index(str(root / ".kitt/toolchain"))
        assert plan.argv[dir_index - 1] == "--tmpfs"
        alias_index = plan.argv.index(GUEST_MAVEN_SETTINGS)
        assert "mirror.example.invalid" in Path(plan.argv[alias_index - 1]).read_text()
        for path in (config, settings):
            relative = path.relative_to(root).as_posix()
            with pytest.raises(PermissionError, match="operator-only"):
                WorkspaceFileSystem(root).read(relative)
            for op, extra in (("repo.read", {}), ("repo.list", {}),
                              ("repo.search", {"query": "mirror"}), ("repo.write_file", {"content": "{}"})):
                outcome = runtime.execute(op, {"path": relative, **extra}, effective_capabilities=capabilities)
                assert not outcome.success and not outcome.requires_approval
                assert "operator-only" in outcome.error
            direct = registry.execute_tool("read_file", {"path": str(path)})
            assert not direct.success and "operator-only" in direct.error
        assert WorkspaceFileSystem(root).list_regular_files(".kitt") == []
        assert config.read_text().startswith('{"maven"')
    finally:
        registry.close()
        sandbox.cleanup(plan)


def test_fresh_writable_shell_cannot_create_operator_state_beneath_unmounted_root(tmp_path, monkeypatch):
    sandbox = ExecutionSandbox(tmp_path, auto_detect=False)
    monkeypatch.setattr(sandbox, "_probe_bwrap", lambda **_: ("/usr/bin/bwrap", (0, 12, 0)))
    plan = sandbox.plan(["sh", "-c", "printf not-run"], tmp_path, require_strong=True)
    try:
        private = str(tmp_path / ".kitt")
        index = plan.argv.index(private)
        assert plan.argv[index - 1:index + 2] == ["--ro-bind", private, private]
    finally:
        sandbox.cleanup(plan)


def test_private_source_aliases_are_rejected_by_semantic_and_handle_readers(workspace):
    from kitt.integrations.ast_grep import AstGrepAdapter
    from kitt.integrations.lsp import LanguageServerClient
    from kitt.integrations.semgrep import SemgrepAdapter
    from kitt.runtime.handles import ContextHandleResolver

    root, _ = workspace
    config = root / ".kitt/toolchain.json"
    config.parent.mkdir()
    config.write_text("{}")
    try:
        (root / "innocent.py").symlink_to(config)
    except (NotImplementedError, OSError):
        pytest.skip("test environment cannot create a link")
    for adapter in (AstGrepAdapter(root), LanguageServerClient(root), SemgrepAdapter(root)):
        with pytest.raises(PermissionError, match="operator-only"):
            adapter._safe_path("innocent.py")
    with pytest.raises(PermissionError, match="operator-only"):
        ContextHandleResolver(root)._resolve_file_slice("innocent.py")


def test_empty_workspace_shell_can_install_local_cli_before_manifest(tmp_path, monkeypatch):
    sandbox = ExecutionSandbox(tmp_path, auto_detect=False)
    monkeypatch.setattr(sandbox, "_probe_bwrap", lambda **_: ("/usr/bin/bwrap", (0, 12, 0)))
    plan = sandbox.plan(["sh"], tmp_path, profile="workspace-write+network", require_strong=True)
    try:
        env = sandbox_subprocess_env(plan)
        prefix = tmp_path / ".kitt-toolchain-cache/npm/global"
        assert env["npm_config_prefix"] == str(prefix)
        assert prefix.is_dir()
        assert str(prefix / "bin") in env["KITT_WORKSPACE_PACKAGE_BINS"].split(":")
        assert "npm_config_offline" not in env
        assert "GOPROXY" not in env or env["GOPROXY"] != "off"
        assert "--unshare-net" not in plan.argv
        assert plan.strong and not plan.network_isolated
        assert plan.argv[plan.argv.index("--ro-bind") + 1:plan.argv.index("--ro-bind") + 3] == ["/", "/"]
        assert not any(value in env for value in ("GITHUB_TOKEN", "OPENAI_API_KEY"))
    finally:
        sandbox.cleanup(plan)


def test_npm_guest_config_can_be_modified_but_sealed_recovery_stays_empty(workspace):
    root, sandbox = workspace
    argv = ["sh", "-c", "npm config set cache /workspace/npm-cache && npm config set script-shell sh"]
    worker = sandbox.plan(argv, root, require_strong=True, profile="workspace-write")
    recovery = sandbox.plan(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], root,
                            require_strong=True, profile="workspace-write+network", preinstalled_toolchain_only=True)
    try:
        assert worker.env_overrides["npm_config_userconfig"] == worker.env_overrides["HOME"] + "/.npmrc"
        assert worker.env_overrides["npm_config_offline"] == "true"
        assert worker.env_overrides["npm_config_globalconfig"] == "/dev/null/kitt"
        assert worker.argv[-3:] == argv
        assert recovery.env_overrides["npm_config_userconfig"] == "/dev/null"
        assert "npm_config_offline" not in recovery.env_overrides
    finally:
        sandbox.cleanup(worker)
        sandbox.cleanup(recovery)


def test_real_npm_guest_config_write_without_host_config(tmp_path, monkeypatch):
    """Actual npm CLI in an emulated private guest HOME, no network or host writes."""
    import os
    import shutil
    import subprocess

    from kitt.security.toolchain_profile import (
        _workspace_cache_environment,
        sanitize_toolchain_environment,
    )

    npm = shutil.which("npm")
    if os.name != "posix" or not npm:
        pytest.skip("requires POSIX npm")
    root, guest, host = (tmp_path / name for name in ("workspace", "guest", "host"))
    for path in (root, guest, host):
        path.mkdir()
    host_npmrc = host / ".npmrc"
    host_npmrc.write_text("script-shell=/host/never-import-this\n")
    monkeypatch.setenv("NPM_CONFIG_USERCONFIG", str(host_npmrc))
    env = dict(os.environ)
    sanitize_toolchain_environment(env)
    env.update(HOME=str(guest))
    env.update(_workspace_cache_environment(
        root, root, ("npm",), network_isolated=True, guest_home=str(guest), sealed_npm_config=False,
    ))

    def run(*args, values=env):
        return subprocess.run([npm, *args], cwd=root, env=values, stdin=subprocess.DEVNULL,
                              text=True, capture_output=True, timeout=15, check=True).stdout.strip()

    run("config", "set", "cache", str(root / "npm-cache"))
    run("config", "set", "script-shell", "sh")
    assert run("config", "get", "script-shell") == "sh"
    assert run("config", "get", "cache") == env["npm_config_cache"]
    assert run("config", "get", "offline") == "true"
    assert "script-shell=sh" in (guest / ".npmrc").read_text()
    assert host_npmrc.read_text() == "script-shell=/host/never-import-this\n"
    fixture = root / "fixture-cli"
    fixture.mkdir()
    (fixture / "package.json").write_text(json.dumps({
        "name": "kitt-fixture-cli", "version": "1.0.0", "bin": {"kitt-fixture-cli": "cli.js"},
    }))
    (fixture / "cli.js").write_text("#!/usr/bin/env node\nconsole.log('fixture-ok');\n")
    run("install", "-g", "--offline", "--ignore-scripts", "--no-audit", "--no-fund", str(fixture))
    bin_path = Path(env["npm_config_prefix"]) / "bin" / "kitt-fixture-cli"
    direct = subprocess.run([str(bin_path)], cwd=root, env=env, text=True,
                            capture_output=True, timeout=5, check=True)
    assert direct.stdout.strip() == "fixture-ok"
    shell = subprocess.run(
        ["sh", "-c", 'export PATH="$KITT_WORKSPACE_PACKAGE_BINS:$PATH"; kitt-fixture-cli'],
        cwd=root, env=env, text=True, capture_output=True, timeout=5, check=True,
    )
    assert shell.stdout.strip() == "fixture-ok"
    sealed = {**env, **_workspace_cache_environment(
        root, root, ("npm",), network_isolated=True, guest_home=str(guest), sealed_npm_config=True,
    )}
    assert run("config", "get", "script-shell", values=sealed) != "sh"
