from pathlib import Path
from types import SimpleNamespace
import shlex

import pytest

from kitt.domain.maven import MAVEN_CACHE_DIR, with_workspace_repository, workspace_maven_script
from kitt.domain.shell_facade import is_readonly_shell_script
from kitt.runtime.core_runtime import SafeRuntime
from kitt.security.execution_sandbox import ExecutionSandbox


def test_readonly_stderr_merge_is_only_enabled_for_progress():
    command = "find . -name 'pom.xml' -ls 2>&1; echo '==='"
    assert not is_readonly_shell_script(command)
    assert is_readonly_shell_script(command, for_progress=True)
    assert not is_readonly_shell_script("find . -delete 2>&1", for_progress=True)
    assert not is_readonly_shell_script("cat pom.xml 2>err", for_progress=True)


def test_standalone_maven_shell_keeps_quoting_and_explicit_cache(tmp_path):
    root = tmp_path / "project with spaces"
    command = "./mvnw -o -Dproject.name='test workspace' test"
    assert shlex.split(workspace_maven_script(command, root)) == [
        "./mvnw", f"-Dmaven.repo.local={root / MAVEN_CACHE_DIR / 'repository'}",
        "-o", "-Dproject.name=test workspace", "test",
    ]
    explicit = "mvn -Dmaven.repo.local=other-repository test"
    assert workspace_maven_script(explicit, root) == explicit
    merged = workspace_maven_script("mvn test 2>&1", root)
    assert merged.endswith(" test 2>&1")
    assert "-Dmaven.repo.local=" in merged
    other = "mvn test; echo done"
    assert workspace_maven_script(other, root) == other
    assert with_workspace_repository(["mvn", "--version"], root) == ["mvn", "--version"]


@pytest.mark.parametrize(("backend", "target"), [("bubblewrap", None), ("docker", Path("/workspace"))])
def test_direct_maven_cache_is_inside_existing_writable_workspace(
    backend, target, tmp_path, monkeypatch,
):
    workspace = tmp_path / "project with spaces"
    workspace.mkdir()
    sandbox = ExecutionSandbox(workspace, auto_detect=False, home_dir=tmp_path)
    if backend == "bubblewrap":
        monkeypatch.setattr(sandbox, "_probe_bwrap", lambda **kw: ("/usr/bin/bwrap", (0, 12, 0)))
    else:
        monkeypatch.setattr(sandbox, "_probe_docker", lambda: ("/usr/bin/docker", "fixture"))
        monkeypatch.setattr(sandbox, "_ensure_toolchain_image", lambda *_, **kw: None)
    plan = sandbox.plan(["mvn", "-o", "test"], workspace, profile="workspace-write", require_strong=True)
    ro = sandbox.plan(["mvn", "-o", "test"], workspace, profile="read-only", require_strong=True)
    try:
        assert plan.network_isolated
        if backend == "bubblewrap":
            assert plan.argv[-3:] == ["mvn", "-o", "test"]
            assert "-Dmaven.repo.local=/tmp/kitt-maven-repository" in plan.env_overrides["MAVEN_ARGS"]
            assert (workspace / MAVEN_CACHE_DIR / "repository").is_dir()
        else:
            assert plan.argv[-4:] == ["mvn", f"-Dmaven.repo.local={target / MAVEN_CACHE_DIR / 'repository'}", "-o", "test"]
            assert (workspace / MAVEN_CACHE_DIR / "repository").is_dir()
        assert ro.argv[-3:] == ["mvn", "-o", "test"]
    finally:
        sandbox.cleanup(plan)
        sandbox.cleanup(ro)


def _result(argv, returncode, stdout="", stderr=""):
    result = SimpleNamespace(
        stdout=stdout, stderr=stderr, returncode=returncode,
        timed_out=False, cancelled=False, truncated=False,
        sandbox_backend="bubblewrap", sandbox_network_isolated=True,
    )
    runtime = SimpleNamespace(
        registry=SimpleNamespace(process_runner=SimpleNamespace(run=lambda *a, **kw: result)),
        autopilot_worktree=SimpleNamespace(current=lambda: None),
    )
    return SafeRuntime._op_autonomous_sandbox_run(runtime, {"argv": argv}, "turn", None)


def test_shell_zero_status_is_not_maven_validation_evidence():
    result = _result(["sh", "-c", "mvn -B test; echo done"], 0, stdout="BUILD FAILURE\ndone")
    assert not result.success
    assert result.data["returncode"] == 0
    assert result.metadata["failure_kind"] == "VALIDATION_STATUS_UNCONFIRMED"
    assert "BUILD FAILURE" in result.data["stdout"]


def test_offline_maven_failure_reports_missing_dependencies_not_success():
    result = _result(
        ["mvn", "-o", "test"], 1, stderr="Cannot access central in offline mode (Maven)",
    )
    assert not result.success
    assert result.data["returncode"] == 1
    assert result.metadata["failure_kind"] == "MAVEN_DEPENDENCIES_UNAVAILABLE"
    assert result.metadata["retry_same_command"] is False


def test_echo_of_command_is_not_evidence_of_validation():
    from kitt.domain.shell_facade import is_validation_process

    assert not is_validation_process(["sh", "-c", 'echo "mvn test"'])
    assert not is_validation_process(["echo", "pytest"])
    assert not is_validation_process(["sh", "-c", "cat > README <<'EOF'\nmvn test\nEOF"])
    assert is_validation_process(["sh", "-c", "export JAVA_HOME=/opt/jdk\nmvn -B -q test"])
    assert is_validation_process(["sh", "-c", "cd module && ./mvnw -DskipTests compile"])


@pytest.mark.parametrize("backend", ["bubblewrap", "docker", "broker"])
def test_host_verifier_uses_same_offline_cache_for_compile_and_tests(backend, tmp_path, monkeypatch):
    import json

    from kitt.tools.process_runner import ProcessRunner
    from kitt.validation.orchestrator import VerificationOrchestrator

    (tmp_path / "pom.xml").write_text("<project/>", encoding="utf-8")
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    sandbox = ExecutionSandbox(tmp_path, auto_detect=False)
    if backend == "bubblewrap":
        monkeypatch.setattr(sandbox, "_probe_bwrap", lambda **kw: ("/usr/bin/bwrap", (0, 12, 0)))
    if backend == "docker":
        monkeypatch.delenv("KITT_AUTOPILOT_IMAGE", raising=False)
        monkeypatch.setattr(sandbox, "_probe_bwrap", lambda **kw: ("/usr/bin/bwrap", (0, 12, 0)))
        monkeypatch.setattr(sandbox, "_probe_docker", lambda: ("/usr/bin/docker", "fixture"))

        def check_preinstalled(docker, image, *, preinstalled_toolchain_only):
            assert docker == "/usr/bin/docker"
            assert image == "maven:latest"
            assert preinstalled_toolchain_only

        monkeypatch.setattr(sandbox, "_ensure_toolchain_image", check_preinstalled)
    if backend == "broker":
        monkeypatch.setattr(sandbox, "_probe_broker", lambda: "/run/kitt-test.sock")

    executed = []

    def popen(argv, **kwargs):
        import io

        executed.append(argv)
        return SimpleNamespace(
            poll=lambda: 0, wait=lambda: 0, returncode=0,
            stdout=io.BytesIO(b"real host check result"),
            stderr=io.BytesIO(),
        )

    monkeypatch.setattr("kitt.tools.process_runner.subprocess.Popen", popen)
    report = VerificationOrchestrator(
        tmp_path, ProcessRunner(str(tmp_path), sandbox=sandbox)
    ).verify(["pom.xml"], force_full=True)

    assert report.ok, report.failure_message()
    assert [step.name for step in report.steps] == ["java.compile", "java.tests"]
    assert len(executed) == 2
    if backend == "bubblewrap":
        assert all("--unshare-net" in command for command in executed)
        maven_commands = [command[command.index("--") + 1:] for command in executed]
        cache = tmp_path / MAVEN_CACHE_DIR / "repository"
    elif backend == "docker":
        assert all(command[command.index("--network") + 1] == "none" for command in executed)
        maven_commands = [command[command.index("/usr/bin/env") + 2:] for command in executed]
        cache = Path("/workspace") / MAVEN_CACHE_DIR / "repository"
    else:
        requests = [json.loads(command[-1]) for command in executed]
        assert all(request["profile"] == "workspace-write" for request in requests)
        assert all(request["op"] == "exec-preinstalled" for request in requests)
        maven_commands = [request["argv"] for request in requests]
        cache = Path("/workspace") / MAVEN_CACHE_DIR / "repository"
    prefix = ["mvn"] if backend == "bubblewrap" else ["mvn", f"-Dmaven.repo.local={cache}"]
    assert maven_commands == [
        [*prefix, "-o", "-q", "-DskipTests", "compile"],
        [*prefix, "-o", "-q", "test"],
    ]


@pytest.mark.parametrize(("stdout", "kind", "guidance"), [
    ("[ERROR] Cannot access central in offline mode (Maven)",
     "MAVEN_DEPENDENCIES_UNAVAILABLE", "approved network-enabled Maven run"),
    (r"[ERROR] java.nio.file.AccessDeniedException: C:\home\.m2\repository",
     "MAVEN_CACHE_UNWRITABLE", ".kitt-maven-cache/repository"),
    ("[ERROR] Fatal error compiling: error: release version 25 not supported",
     "MAVEN_JDK_UNAVAILABLE", "do not change the project's Java version"),
    ("bwrap: execvp mvn: No such file or directory",
     "MAVEN_EXECUTABLE_UNAVAILABLE", "Install Maven in the active sandbox worker"),
])
def test_host_verifier_keeps_maven_blocker_and_real_exit_status(
    tmp_path, monkeypatch, stdout, kind, guidance,
):
    from kitt.validation.orchestrator import VerificationOrchestrator

    (tmp_path / "pom.xml").write_text("<project/>", encoding="utf-8")
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(
            returncode=1, stdout=stdout, stderr="JVM warning", sandbox_network_isolated=True,
        )

    report = VerificationOrchestrator(
        tmp_path, SimpleNamespace(run=run)
    ).verify(["pom.xml"], force_full=True)

    assert not report.ok
    assert report.status == "UNAVAILABLE"
    assert report.command_returncode == 1
    assert len(calls) == 1
    assert report.as_dict()["steps"][0]["failure_kind"] == kind
    assert guidance in report.failure_message()
    assert stdout in report.command_output


def test_host_verifier_never_falls_back_to_unconfined_maven(tmp_path, monkeypatch):
    from kitt.tools.process_runner import ProcessRunner
    from kitt.validation.orchestrator import VerificationOrchestrator

    (tmp_path / "pom.xml").write_text("<project/>", encoding="utf-8")
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    sandbox = ExecutionSandbox(tmp_path, auto_detect=False)
    calls = []

    def popen(*args, **kwargs):
        calls.append(args)
        raise AssertionError("The verifier must not start an unconfined Maven process")

    monkeypatch.setattr("kitt.tools.process_runner.subprocess.Popen", popen)
    report = VerificationOrchestrator(
        tmp_path, ProcessRunner(str(tmp_path), sandbox=sandbox)
    ).verify(["pom.xml"], force_full=True)

    assert not report.ok
    assert report.status == "UNAVAILABLE"
    assert report.as_dict()["steps"][0]["failure_kind"] == "MAVEN_SANDBOX_UNAVAILABLE"
    assert "Configure a supported worker" in report.failure_message()
    assert calls == []


def test_host_verifier_does_not_download_missing_preferred_docker_image(
    tmp_path, monkeypatch,
):
    from kitt.tools.process_runner import ProcessRunner
    from kitt.validation.orchestrator import VerificationOrchestrator

    (tmp_path / "pom.xml").write_text("<project/>", encoding="utf-8")
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    monkeypatch.delenv("KITT_AUTOPILOT_IMAGE", raising=False)
    sandbox = ExecutionSandbox(tmp_path, auto_detect=False)
    monkeypatch.setattr(sandbox, "_probe_bwrap", lambda **kw: ("/usr/bin/bwrap", (0, 12, 0)))
    monkeypatch.setattr(sandbox, "_probe_docker", lambda: ("/usr/bin/docker", "fixture"))
    actions = []

    def docker(argv, **kwargs):
        actions.append(argv)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr("kitt.security.execution_sandbox.subprocess.run", docker)
    report = VerificationOrchestrator(
        tmp_path, ProcessRunner(str(tmp_path), sandbox=sandbox)
    ).verify(["pom.xml"], force_full=True)

    assert not report.ok
    assert report.as_dict()["steps"][0]["failure_kind"] == "MAVEN_SANDBOX_UNAVAILABLE"
    assert "preload it before offline verification" in report.failure_message()
    assert len(actions) == 1
    assert actions[0][:4] == ["/usr/bin/docker", "image", "inspect", "maven:latest"]
