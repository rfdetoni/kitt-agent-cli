"""Cache parity without changing the governed workspace or network authority."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from kitt.security.autopilot_broker import DockerBroker
from kitt.security.execution_sandbox import ExecutionSandbox, SandboxUnavailable
from kitt.security.toolchain_profile import detect_toolchains


def _env(argv: list[str]) -> dict[str, str]:
    return dict(arg.split("=", 1) for i, arg in enumerate(argv) if i and argv[i - 1] == "--env")


@pytest.mark.parametrize(("argv", "family", "expected"), [
    (["mvn", "test"], "maven", {"MAVEN_USER_HOME": "/workspace/.kitt-maven-cache/wrapper-home",
                              "MAVEN_ARGS": "-B -ntp -o -Dmaven.repo.local=/workspace/.kitt-maven-cache/repository"}),
    (["./gradlew", "--offline", "test"], "gradle", {"GRADLE_USER_HOME": "/workspace/.kitt-toolchain-cache/gradle"}),
    (["npm", "test"], "npm", {"npm_config_cache": "/workspace/.kitt-toolchain-cache/npm",
                              "npm_config_userconfig": "/home/kitt/.npmrc", "npm_config_offline": "true"}),
    (["cargo", "check"], "cargo", {"CARGO_HOME": "/workspace/.kitt-toolchain-cache/cargo", "CARGO_NET_OFFLINE": "true"}),
    (["uv", "run", "pytest"], "python", {"UV_CACHE_DIR": "/workspace/.kitt-toolchain-cache/python/uv",
                                       "PIP_CACHE_DIR": "/workspace/.kitt-toolchain-cache/python/pip", "UV_OFFLINE": "true"}),
    (["go", "test", "./..."], "go", {"GOMODCACHE": "/workspace/.kitt-toolchain-cache/go/modules",
                                    "GOCACHE": "/workspace/.kitt-toolchain-cache/go/build", "GOPROXY": "off"}),
    (["dotnet", "test", "--no-restore"], "dotnet", {"NUGET_PACKAGES": "/workspace/.kitt-toolchain-cache/dotnet/packages",
                                                 "NUGET_HTTP_CACHE_PATH": "/workspace/.kitt-toolchain-cache/dotnet/http"}),
])
def test_direct_docker_uses_only_fixed_workspace_cache_defaults(tmp_path, monkeypatch, argv, family, expected):
    sandbox = ExecutionSandbox(tmp_path, auto_detect=False)
    monkeypatch.setattr(sandbox, "_ensure_toolchain_image", lambda *_a, **_kw: None)
    for key in ("MAVEN_OPTS", "GRADLE_USER_HOME", "NPM_CONFIG_CACHE", "CARGO_HOME", "UV_CACHE_DIR",
                "PIP_INDEX_URL", "GOMODCACHE", "NUGET_PACKAGES"):
        monkeypatch.setenv(key, "/host/private/credential-store")
    plan = sandbox._docker_plan("docker", "prepared:image", "workspace-write", argv, tmp_path)
    resolved = _env(plan.argv)
    assert all(resolved[k] == v for k, v in expected.items())
    assert plan.toolchains == (family,)
    assert plan.argv[plan.argv.index("--network") + 1] == "none"
    assert plan.argv[-len(argv):] == argv
    assert "/host/private" not in " ".join(plan.argv)
    assert sum(x.startswith("type=bind,") for x in plan.argv) == 1
    for value in expected.values():
        if value.startswith("/workspace/"):
            assert (tmp_path / value.removeprefix("/workspace/")).is_dir()


def test_docker_no_cache_writes_for_readonly_or_generic_probe(tmp_path, monkeypatch):
    sandbox = ExecutionSandbox(tmp_path, auto_detect=False)
    monkeypatch.setattr(sandbox, "_ensure_toolchain_image", lambda *_a, **_kw: None)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='fixture'\n")
    for profile, argv in (("read-only", ["uv", "cache", "dir"]), ("workspace-write", ["git", "status"])):
        plan = sandbox._docker_plan("docker", "prepared:image", profile, argv, tmp_path)
        assert plan.toolchains == ()
        assert "UV_CACHE_DIR" not in _env(plan.argv)
        assert not (tmp_path / ".kitt-toolchain-cache").exists()
        if profile == "read-only":
            assert f"type=bind,src={tmp_path},dst=/workspace,readonly" in plan.argv


def test_docker_cache_rejects_symlink_and_preserves_maven_override(tmp_path, monkeypatch):
    sandbox = ExecutionSandbox(tmp_path, auto_detect=False)
    monkeypatch.setattr(sandbox, "_ensure_toolchain_image", lambda *_a, **_kw: None)
    python = tmp_path / ".kitt-toolchain-cache" / "python"
    python.mkdir(parents=True)
    redirect = tmp_path / "must-not-be-touched"
    try:
        (python / "uv").symlink_to(redirect, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(SandboxUnavailable, match="workspace-local Docker toolchain cache"):
        sandbox._docker_plan("docker", "prepared:image", "workspace-write", ["uv", "sync"], tmp_path)
    assert not redirect.exists()
    argv = ["sh", "-c", "mvn -Dmaven.repo.local=/workspace/mvn-own test"]
    plan = sandbox._docker_plan("docker", "prepared:image", "workspace-write", argv, tmp_path)
    assert _env(plan.argv)["MAVEN_ARGS"] == "-B -ntp -o"
    assert plan.argv[-len(argv):] == argv


def test_broker_exec_reuses_cache_between_authorized_workers(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_BROKER_ALLOW_NETWORK", "true")
    broker = DockerBroker(str(tmp_path), broker_root=str(tmp_path))
    calls: list[list[str]] = []
    monkeypatch.setattr(broker, "_worker", lambda *_a, **_kw: "worker-kept-by-broker")
    def run(argv, **_kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="", stderr="", timed_out=False)
    monkeypatch.setattr(broker.runner, "run", run)

    for profile in ("workspace-write+network", "workspace-write", "read-only"):
        outcome = broker.execute({"argv": ["uv", "cache", "dir"], "profile": profile})
        assert outcome["returncode"] == 0
    online, offline, read = map(_env, calls)
    assert online["UV_CACHE_DIR"] == offline["UV_CACHE_DIR"] == "/workspace/.kitt-toolchain-cache/python/uv"
    assert online["UV_PYTHON_DOWNLOADS"] == offline["UV_PYTHON_DOWNLOADS"] == "never"
    assert "UV_OFFLINE" not in online and offline["UV_OFFLINE"] == "true"
    assert not read
    assert all(call[-4:] == ["worker-kept-by-broker", "uv", "cache", "dir"] for call in calls)


def test_broker_network_denial_does_not_create_cache_or_call_docker(tmp_path, monkeypatch):
    monkeypatch.delenv("KITT_BROKER_ALLOW_NETWORK", raising=False)
    broker = DockerBroker(str(tmp_path), broker_root=str(tmp_path))
    def no_docker(*_args, **_kwargs):
        pytest.fail("network authority must be validated before Docker or cache setup")
    monkeypatch.setattr(broker, "_call", no_docker)
    with pytest.raises(PermissionError, match="network"):
        broker.execute({"argv": ["uv", "sync"], "profile": "workspace-write+network"})
    assert not (tmp_path / ".kitt-toolchain-cache").exists()


def test_manifest_discovery_is_bounded_and_does_not_reroute_generic_docker(tmp_path: Path):
    (tmp_path / "uv.lock").write_text("")
    (tmp_path / "go.mod").write_text("")
    (tmp_path / "fixture.csproj").write_text("")
    assert detect_toolchains(tmp_path, tmp_path) == ("dotnet", "go", "python")
    assert ExecutionSandbox._select_toolchain_image("prepared:image", ["sh"], tmp_path) == "prepared:image"
    for i in range(129):
        (tmp_path / str(i)).touch()
    assert detect_toolchains(tmp_path, tmp_path) == ("go", "python")
    assert detect_toolchains(tmp_path, tmp_path, ["dotnet", "test"]) == ("dotnet", "go", "python")


def test_pipeline_wrapper_keeps_original_node_image_cache_and_isolation(tmp_path, monkeypatch):
    from kitt.security.execution_sandbox import shell_pipeline_argv

    sandbox = ExecutionSandbox(tmp_path, auto_detect=False)
    monkeypatch.setattr(sandbox, "_ensure_toolchain_image", lambda *_a, **_kw: None)
    argv = ["sh", "-c", "npx -y @angular/cli@21 new kitt-app --defaults --skip-git --skip-install 2>&1 | tail -20"]
    command = shell_pipeline_argv(argv)
    plan = sandbox._docker_plan("docker", "prepared:image", "workspace-write", argv, tmp_path)
    assert plan.argv[-len(command):] == command
    assert plan.argv[-len(command) - 1] == "node:lts"
    assert plan.toolchains == ("npm",)
    assert _env(plan.argv)["npm_config_offline"] == "true"
    assert plan.network_isolated and plan.strong


def test_preinstalled_recovery_docker_does_not_import_guest_npmrc(tmp_path, monkeypatch):
    sandbox = ExecutionSandbox(tmp_path, auto_detect=False)
    monkeypatch.setattr(sandbox, "_ensure_toolchain_image", lambda *_a, **_kw: None)
    plan = sandbox._docker_plan("docker", "prepared:image", "workspace-write+network",
                                ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], tmp_path,
                                preinstalled_toolchain_only=True)
    resolved = _env(plan.argv)
    assert resolved["npm_config_userconfig"] == "/dev/null"
    assert resolved["npm_config_globalconfig"] == "/dev/null/kitt"
    assert "npm_config_offline" not in resolved


def test_broker_keeps_recovery_config_sealed_from_retained_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_BROKER_ALLOW_NETWORK", "true")
    broker = DockerBroker(str(tmp_path), broker_root=str(tmp_path))
    calls: list[list[str]] = []
    monkeypatch.setattr(broker, "_worker", lambda *_a, **_kw: "worker-kept-by-broker")

    def run(argv, **_kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="", stderr="", timed_out=False)

    monkeypatch.setattr(broker.runner, "run", run)
    payload = {"argv": ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"],
               "profile": "workspace-write+network"}
    assert broker.execute(payload)["returncode"] == 0
    assert broker.execute(payload, preinstalled_toolchain_only=True)["returncode"] == 0
    normal, sealed = map(_env, calls)
    assert normal["npm_config_userconfig"] == "/home/kitt/.npmrc"
    assert sealed["npm_config_userconfig"] == "/dev/null"
    assert normal["npm_config_cache"] == sealed["npm_config_cache"]
