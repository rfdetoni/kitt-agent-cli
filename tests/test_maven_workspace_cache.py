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
        monkeypatch.setattr(sandbox, "_ensure_toolchain_image", lambda *_: None)
    plan = sandbox.plan(["mvn", "-o", "test"], workspace, profile="workspace-write", require_strong=True)
    ro = sandbox.plan(["mvn", "-o", "test"], workspace, profile="read-only", require_strong=True)
    try:
        assert plan.network_isolated
        root = target or workspace
        assert plan.argv[-4:] == ["mvn", f"-Dmaven.repo.local={root / MAVEN_CACHE_DIR / 'repository'}", "-o", "test"]
        assert ro.argv[-3:] == ["mvn", "-o", "test"]
        assert not (workspace / MAVEN_CACHE_DIR).exists()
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
