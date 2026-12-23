from __future__ import annotations

import json
import time
from dataclasses import replace
from unittest.mock import patch

import pytest

from kitt.composition.runtime import KittRuntime
from kitt.core.execution_request import ExecutionRequest
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_events import ApprovalRequired, TurnCompleted, TurnFailed
from kitt.domain.entities import ModelProfile
from kitt.runtime.operations import model_visible_operation_names
from kitt.security.capabilities import CAP_PROCESS_RUN, CAP_REPO_READ, CAP_REPO_WRITE
from kitt.security.context import ExecutionSecurityContext
from kitt.tools.process_runner import ProcessResult


_BAD_MAVEN = (
    "[ERROR] Could not resolve dependencies: org.springframework.boot:"
    "spring-boot-starter-web:jar:4.1.2 has not been downloaded before in offline mode"
)
_MAVEN_ARG = "-Dmaven.repo.local=.mvn-local/repo"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    (tmp_path / "pom.xml").write_text("<project><modelVersion>4.0.0</modelVersion></project>")
    cache = tmp_path / ".mvn-local/repo/org/springframework/boot/spring-boot-starter-web/4.1.2"
    cache.mkdir(parents=True)
    (cache / "spring-boot-starter-web-4.1.2.pom").write_text("<project/>")
    (cache / "spring-boot-starter-web-4.1.2.jar.sha1").write_text("placeholder")
    jar = cache / "spring-boot-starter-web-4.1.2.jar"
    runtime = KittRuntime.build(
        str(tmp_path), RuntimeConfig(history_enabled=True, persistence_enabled=True),
    )
    try:
        runtime.policy.autonomy = runtime.autonomy_store.set_preset("allow-all")
        conv = runtime.history.new_conversation("toolchain recovery")["id"]
        sec = ExecutionSecurityContext.create_user_context(
            workspace_id=runtime.workspace_id, conversation_id=conv, turn_id="recover",
            capabilities={CAP_REPO_READ, CAP_REPO_WRITE, CAP_PROCESS_RUN},
        )
        with runtime.database.get_connection() as connection:
            connection.execute(
                "INSERT INTO turns(id,conversation_id,ordinal,state,mode,started_at) "
                "VALUES(?,?,1,'RUNNING','auto',?)",
                (sec.turn_id, conv, time.time()),
            )
        calls = []
        monkeypatch.setattr(runtime.registry.process_runner.sandbox, "is_strong_available", lambda _profile: True)

        def worker(argv, **options):
            calls.append((tuple(argv), options))
            assert options["require_strong_sandbox"]
            online = options["sandbox_profile"] == "workspace-write+network"
            offline = options["sandbox_profile"] == "workspace-write"
            assert online or offline
            if online:
                assert options["preinstalled_toolchain_only"]
                assert argv[-1].endswith(":3.8.1:go-offline") and "test" not in argv
                jar.write_bytes(b"fixture jar")
            return ProcessResult(
                list(argv), 0 if online or jar.exists() else 1, "",
                "" if online or jar.exists() else _BAD_MAVEN, 1,
                sandbox_profile=options["sandbox_profile"], sandbox_backend="bubblewrap",
                sandbox_strong=True, sandbox_network_isolated=offline,
            )

        monkeypatch.setattr(runtime.registry.process_runner, "run", worker)
        yield runtime, sec, calls, jar
    finally:
        runtime.close()


def _call(runtime, sec, raw, *, operation="sandbox.run", grant=None, approval_id=None):
    args = {"operation": operation, "arguments": raw}
    return runtime.registry.execute_tool(
        "kitt_runtime", args, turn_id=sec.turn_id, conversation_id=sec.conversation_id,
        workspace_id=sec.workspace_id, security_context=sec, grant=grant, expected_approval_id=approval_id,
    )


def _from_model(runtime, sec, *, name="kitt_runtime", raw=None):
    raw = raw or {"argv": ["sh", "-c", f"./mvnw test {_MAVEN_ARG} -q"], "shell_session": True}
    args = raw if name == "run_command" else {"operation": "process.run", "arguments": raw}
    cmd = TurnCommand(
        conversation_id=sec.conversation_id, prompt="run project tests",
        mode="auto", turn_id=sec.turn_id, security_context=sec,
    )
    request = ExecutionRequest(
        system_prompt="Use the registered host tool.",
        messages=[{"role": "user", "content": cmd.prompt}],
        enabled_tools=[name], agent_route="agent-loop",
    )
    response = json.dumps({
        "action": "use_tool", "tool": name, "tool_input": args,
        "content": None, "reasoning_summary": "run the existing validation", "loop": None,
    })
    with patch.object(runtime.processor, "_stream_execution_response", return_value=iter([(response, None)])) as llm:
        events = list(runtime.processor._execute_tool_loop_core(
            cmd, request, ModelProfile(backend="openai", model="fixture"), None, runtime.workspace_id, sec,
        ))
        llm.assert_called_once()
    approvals = [event for event, _, _ in events if isinstance(event, ApprovalRequired)]
    assert len(approvals) == 1, events
    return approvals[0]


@pytest.mark.parametrize("resolution", ["approved", "denied", "stale"])
def test_pending_maven_download_is_single_use_then_offline_without_llm(workspace, tmp_path, resolution):
    runtime, sec, calls, jar = workspace
    approval = _from_model(runtime, sec)
    assert approval.tool_name == "project.prepare"
    assert approval.args["toolchain"] == "maven" and approval.args["project"] == "pom.xml"
    assert approval.args["cache"] == ".mvn-local/repo" and approval.args["network"] is True
    assert calls[0][0] == ("mvn", "-o", "-q", _MAVEN_ARG, "test")  # no wrapper installed
    assert len(calls) == 1 and not jar.exists()
    persisted = runtime.history.repo.get_valid_pending_action(f"pa_{sec.turn_id}", runtime.workspace_id)
    assert persisted.normalized_args == {"operation": "project.prepare", "arguments": approval.args}
    retry = _call(runtime, sec, {"argv": ["mvn", "test", _MAVEN_ARG, "-q", "-o"]})
    assert not retry.success and not retry.requires_approval
    assert retry.metadata["retry_same_command"] is False
    forged = _call(runtime, sec, approval.args, operation="project.prepare")
    assert not forged.success and len(calls) == 1
    grant = None
    if resolution == "denied":
        runtime.approval.deny(approval.approval_request_id)
    else:
        if resolution == "stale":
            (tmp_path / "pom.xml").write_text("<project><!-- changed --></project>")
        grant = runtime.approval.issue_grant(
            sec.turn_id, sec.conversation_id, sec.workspace_id, approval.action_hash,
            approval_id=approval.approval_request_id,
        )
        assert grant is not None
    with patch.object(runtime.processor, "_stream_execution_response", side_effect=AssertionError("no model call on resume")):
        events = list(runtime.processor.continue_turn(sec.turn_id, grant))

    if resolution != "approved":
        assert any(isinstance(event, TurnFailed) for event in events)
        assert len(calls) == 1 and not jar.exists()
        return

    assert any(isinstance(event, TurnCompleted) and "offline check passed" in event.response for event in events), events
    assert len(calls) == 3 and jar.is_file()
    assert [row[1]["sandbox_profile"] for row in calls] == [
        "workspace-write", "workspace-write+network", "workspace-write",
    ]
    assert calls[0][0] == calls[2][0]
    assert runtime.approval.is_nonce_used(grant.nonce)
    assert not _call(
        runtime, sec, approval.args, operation="project.prepare", grant=grant,
        approval_id=approval.approval_request_id,
    ).success and len(calls) == 3


def test_direct_run_command_offers_same_bound_project_preparation(workspace):
    runtime, sec, calls, _ = workspace
    result = runtime.registry.execute_tool(
        "run_command", {"argv": ["mvn", "test", _MAVEN_ARG]},
        conversation_id=sec.conversation_id, workspace_id=sec.workspace_id,
        turn_id=sec.turn_id, security_context=sec,
    )
    assert result.requires_approval and result.metadata["approval_action"] == "project.prepare"
    assert len(calls) == 1 and calls[0][1]["sandbox_profile"] == "workspace-write"


def test_host_preparation_never_visible_as_a_model_operation(monkeypatch):
    monkeypatch.setenv("KITT_PROJECT_TOOL_WIRE", "1")
    assert "project.test" in model_visible_operation_names()
    assert "project.prepare" not in model_visible_operation_names()


def test_real_cache_change_unblocks_offline_gate_in_following_turn(workspace):
    runtime, sec, calls, jar = workspace
    result = _call(runtime, sec, {"argv": ["mvn", "test", _MAVEN_ARG]})
    assert result.requires_approval and len(calls) == 1
    later = replace(sec, turn_id="later")
    retry = _call(runtime, later, {"argv": ["mvn", "-o", _MAVEN_ARG, "--quiet", "test"]})
    assert not retry.success and not retry.requires_approval and len(calls) == 1
    jar.write_bytes(b"operator provisioned missing artifact")
    result = _call(runtime, later, {"argv": ["mvn", "test", _MAVEN_ARG, "-o"]})
    assert result.success and not result.requires_approval and len(calls) == 2
    assert all(row[1]["sandbox_profile"] == "workspace-write" for row in calls)


def test_unknown_missing_executable_returns_nonretryable_without_network(workspace, monkeypatch):
    runtime, sec, calls, _ = workspace

    def unavailable(argv, **options):
        calls.append((tuple(argv), options))
        return ProcessResult(
            list(argv), 127, "", "sh: 1: eval: ./missing-tool: not found", 1,
            sandbox_profile=options["sandbox_profile"], sandbox_backend="bubblewrap",
            sandbox_strong=True, sandbox_network_isolated=True,
        )

    monkeypatch.setattr(runtime.registry.process_runner, "run", unavailable)
    result = _call(runtime, sec, {"argv": ["./missing-tool", "test"]})
    assert not result.success and not result.requires_approval
    assert result.metadata["failure_kind"] == "TOOLCHAIN_EXECUTABLE_UNAVAILABLE"
    assert result.metadata["retry_same_command"] is False
    assert len(calls) == 1 and calls[0][1]["sandbox_profile"] == "workspace-write"


def test_dynamic_provider_exact_download_approval_and_real_status(workspace, monkeypatch):
    runtime, sec, calls, jar = workspace
    failure = (
        "[ERROR] The following artifacts could not be resolved: "
        "org.apache.maven.surefire:surefire-junit-platform:jar:3.5.6 (absent): "
        "Cannot access central in offline mode (Maven)"
    )
    def worker(argv, **options):
        calls.append((tuple(argv), options))
        online = options["sandbox_profile"] == "workspace-write+network"
        if online:
            assert argv[-2:] == [
                "org.apache.maven.plugins:maven-dependency-plugin:3.8.1:get",
                "-Dartifact=org.apache.maven.surefire:surefire-junit-platform:3.5.6:jar",
            ]
            jar.write_bytes(b"fixture")
        return ProcessResult(
            list(argv), 0 if online or jar.exists() else 1, "", "" if online or jar.exists() else failure, 1,
            sandbox_profile=options["sandbox_profile"], sandbox_backend="bubblewrap",
            sandbox_strong=True, sandbox_network_isolated=not online,
        )

    monkeypatch.setattr(runtime.registry.process_runner, "run", worker)
    raw = {"argv": ["sh", "-c", f"mvn test -Dtest=CnpjValidatorTest {_MAVEN_ARG} -q 2>&1 | tail -30"], "shell_session": True}
    approval = _from_model(runtime, sec, raw=raw)
    plan = approval.args
    assert plan["argv"][-1] == "-Dartifact=org.apache.maven.surefire:surefire-junit-platform:3.5.6:jar"
    assert calls[0][0] == ("mvn", "-o", "-q", _MAVEN_ARG, "-Dtest=CnpjValidatorTest", "test")
    assert plan["offline_argv"] == list(calls[0][0])
    assert len(calls) == 1
    # Cache corruption is blocked before a process can run.
    copy = _call(runtime, sec, {"argv": ["sh", "-c", "cp a.jar .mvn-local/repo/fake.jar"]})
    assert not copy.success and copy.metadata["failure_kind"] == "DEPENDENCY_CACHE_MUTATION_DENIED"
    assert len(calls) == 1

    grant = runtime.approval.issue_grant(
        sec.turn_id, sec.conversation_id, sec.workspace_id, approval.action_hash,
        approval_id=approval.approval_request_id,
    )
    assert grant is not None
    with patch.object(runtime.processor, "_stream_execution_response", side_effect=AssertionError("no model call on resume")):
        events = list(runtime.processor.continue_turn(sec.turn_id, grant))
    assert any(isinstance(event, TurnCompleted) and "offline check passed" in event.response for event in events)
    assert len(calls) == 3 and calls[0][0] == calls[2][0]


def test_exact_log_shape_requests_approval_and_propagates_real_test_failure(workspace, monkeypatch):
    runtime, sec, calls, jar = workspace
    def worker(argv, **options):
        calls.append((tuple(argv), options))
        online = options["sandbox_profile"] == "workspace-write+network"
        if online:
            jar.write_bytes(b"fixture")
        return ProcessResult(
            list(argv), 0 if online else 1, "",
            "" if online else ("[ERROR] Tests run: 14, Failures: 5" if jar.exists() else _BAD_MAVEN), 1,
            sandbox_profile=options["sandbox_profile"], sandbox_backend="bubblewrap",
            sandbox_strong=True, sandbox_network_isolated=not online,
        )
    monkeypatch.setattr(runtime.registry.process_runner, "run", worker)
    raw = {"argv": ["sh", "-c", "which mvn && mvn test -Dtest=CnpjValidatorTest "
        "-Dsurefire.useFile=false 2>&1 | tail -40"], "shell_session": True}
    approval = _from_model(runtime, sec, raw=raw)
    assert approval.tool_name == "project.prepare"
    assert calls[0][0] == (
        "mvn", "-o", "-q", "-Dmaven.repo.local=.kitt-maven-cache/repository",
        "-Dtest=CnpjValidatorTest", "-Dsurefire.useFile=false", "test",
    )
    assert len(calls) == 1
    grant = runtime.approval.issue_grant(
        sec.turn_id, sec.conversation_id, sec.workspace_id, approval.action_hash,
        approval_id=approval.approval_request_id,
    )
    assert grant is not None
    result = _call(runtime, sec, approval.args, operation="project.prepare", grant=grant,
                   approval_id=approval.approval_request_id)
    assert not result.success and not result.requires_approval
    assert "Failures: 5" in result.error
    assert len(calls) == 3 and calls[0][0] == calls[2][0]


def test_missing_parent_warms_project_instead_of_only_fetching_parent(workspace, monkeypatch):
    runtime, sec, calls, _ = workspace
    def worker(argv, **options):
        calls.append((tuple(argv), options))
        return ProcessResult(list(argv), 1, "",
            "[FATAL] Non-resolvable parent POM: The following artifacts could not be resolved: "
            "org.springframework.boot:spring-boot-starter-parent:pom:4.1.2 (absent): "
            "Cannot access central in offline mode", 1,
            sandbox_profile=options["sandbox_profile"], sandbox_backend="bubblewrap",
            sandbox_strong=True, sandbox_network_isolated=True)

    monkeypatch.setattr(runtime.registry.process_runner, "run", worker)
    approval = _from_model(runtime, sec, raw={"argv": ["sh", "-c",
        "./mvnw test -pl . -Dtest=CnpjValidatorTest -Dsurefire.useFile=false 2>&1 | tail -40"],
        "shell_session": True})
    assert approval.args["argv"][-1].endswith(":go-offline")
    assert calls[0][0][0] == "mvn"
    assert len(calls) == 1


@pytest.mark.parametrize("stale", [False, True])
def test_go_dependency_recovery_approval_and_offline_replay(workspace, tmp_path, monkeypatch, stale):
    runtime, sec, calls, _ = workspace
    mod, sums = tmp_path / "go.mod", tmp_path / "go.sum"
    mod.write_text("module example.org/app\ngo 1.25\n")
    sums.write_text("example.org/pkg v1.0.0 h1:fixture\n")
    downloaded = False
    def worker(argv, **options):
        nonlocal downloaded
        calls.append((tuple(argv), options))
        online = options["sandbox_profile"] == "workspace-write+network"
        if online:
            assert argv[:3] == ["go", "mod", "download"]
            copy = tmp_path / argv[-1].removeprefix("-modfile=")
            assert copy.read_text() == mod.read_text()
            assert copy.with_suffix(".sum").read_text() == sums.read_text()
            copy.write_text("changed only the staged file")
            downloaded = True
        else:
            assert tuple(argv) == ("go", "test", "-mod=readonly", "./...")
        return ProcessResult(
            list(argv), 0 if downloaded else 1, "",
            "" if downloaded else "module lookup disabled by GOPROXY=off", 1,
            sandbox_profile=options["sandbox_profile"], sandbox_backend="bubblewrap",
            sandbox_strong=True, sandbox_network_isolated=not online,
        )
    monkeypatch.setattr(runtime.registry.process_runner, "run", worker)
    approval = _from_model(runtime, sec, raw={"argv": ["go", "test", "./..."]})
    assert approval.args["toolchain"] == "go"
    assert len(calls) == 1
    assert not _call(runtime, sec, {"argv": ["go", "test", "-mod=readonly", "./..."]}).success
    assert len(calls) == 1
    if stale:
        sums.write_text("different lock checksum")
    grant = runtime.approval.issue_grant(sec.turn_id, sec.conversation_id, sec.workspace_id,
                                        approval.action_hash, approval_id=approval.approval_request_id)
    assert grant is not None
    with patch.object(runtime.processor, "_stream_execution_response", side_effect=AssertionError("no model calls")):
        events = list(runtime.processor.continue_turn(sec.turn_id, grant))
    if stale:
        assert any(isinstance(event, TurnFailed) for event in events)
        assert not downloaded and len(calls) == 1
    else:
        assert any(isinstance(event, TurnCompleted) and "offline check passed" in event.response for event in events)
        assert downloaded and len(calls) == 3
        assert calls[0][0] == calls[2][0]
        assert mod.read_text() == "module example.org/app\ngo 1.25\n"
        assert sums.read_text() == "example.org/pkg v1.0.0 h1:fixture\n"
        assert runtime.approval.is_nonce_used(grant.nonce)


@pytest.mark.parametrize("stale", [False, True])
def test_manifestless_generator_prompts_once_and_only_executes_offline(tmp_path, monkeypatch, stale):
    root = tmp_path / "bootstrap"
    root.mkdir()
    runtime = KittRuntime.build(str(root), RuntimeConfig(history_enabled=True, persistence_enabled=True))
    try:
        runtime.policy.autonomy = runtime.autonomy_store.set_preset("allow-all")
        conv = runtime.history.new_conversation("generator recovery")["id"]
        sec = ExecutionSecurityContext.create_user_context(
            workspace_id=runtime.workspace_id, conversation_id=conv, turn_id="bootstrap",
            capabilities={CAP_REPO_READ, CAP_REPO_WRITE, CAP_PROCESS_RUN},
        )
        with runtime.database.get_connection() as connection:
            connection.execute(
                "INSERT INTO turns(id,conversation_id,ordinal,state,mode,started_at) "
                "VALUES(?,?,1,'RUNNING','auto',?)",
                (sec.turn_id, conv, time.time()),
            )
        calls = []
        monkeypatch.setattr(runtime.registry.process_runner.sandbox, "is_strong_available", lambda _profile: True)

        def worker(argv, **options):
            assert options["require_strong_sandbox"]
            calls.append((tuple(argv), options["sandbox_profile"]))
            online = options["sandbox_profile"] == "workspace-write+network"
            if online:
                assert argv[:2] == ["sh", "-c"]
                script = argv[2]
                assert "npm config get allow-git allow-file allow-directory allow-remote" in script
                assert "exec npm install --ignore-scripts" in script and "@angular/cli@21" in script
                assert "--registry=https://registry.npmjs.org" in script and "--allow-remote=none" in script
                assert "npx" not in script and "new kitt-app" not in script
                assert options["preinstalled_toolchain_only"]
                returncode, stderr = 0, ""
            elif len(calls) == 1:
                assert argv[:3] == ["npx", "--offline", "-y"]
                returncode, stderr = 1, "npm error code ENOTCACHED"
            else:
                assert argv == list(calls[0][0])
                (root / "kitt-app").mkdir()
                (root / "kitt-app/package.json").write_text("{}")
                returncode, stderr = 0, ""
            return ProcessResult(list(argv), returncode, "", stderr, 1,
                                 sandbox_profile=options["sandbox_profile"], sandbox_backend="bubblewrap",
                                 sandbox_strong=True, sandbox_network_isolated=not online)

        monkeypatch.setattr(runtime.registry.process_runner, "run", worker)
        raw = {"argv": ["sh", "-c", "npx -y @angular/cli@21 new kitt-app --defaults --skip-git --skip-install 2>&1 | tail -20"],
               "shell_session": True}
        approval = _from_model(runtime, sec, raw=raw)
        assert approval.tool_name == "project.prepare"
        assert approval.args["project"] == "kitt-app" and approval.args["toolchain"] == "npm"
        assert len(calls) == 1 and not (root / "package.json").exists()
        assert not (root / "kitt-app").exists()
        if stale:
            (root / "kitt-app").mkdir()
        grant = runtime.approval.issue_grant(
            sec.turn_id, sec.conversation_id, sec.workspace_id, approval.action_hash,
            approval_id=approval.approval_request_id,
        )
        assert grant is not None
        with patch.object(runtime.processor, "_stream_execution_response", side_effect=AssertionError("no model call on resume")):
            events = list(runtime.processor.continue_turn(sec.turn_id, grant))
        if stale:
            assert any(isinstance(e, TurnFailed) for e in events) and len(calls) == 1
        else:
            assert any(isinstance(e, TurnCompleted) and "offline generator created kitt-app" in e.response
                       and "Only project scaffolding is complete" in e.response for e in events), events
            assert len(calls) == 3 and calls[0] == calls[2]
            assert (root / "kitt-app/package.json").exists() and not (root / "package.json").exists()
            assert runtime.approval.is_nonce_used(grant.nonce)
            assert not _call(runtime, sec, approval.args, operation="project.prepare", grant=grant,
                             approval_id=approval.approval_request_id).success and len(calls) == 3
    finally:
        runtime.close()


@pytest.mark.parametrize("operation", ["sandbox.run", "process.run"])
@pytest.mark.parametrize("created", [False, True])
def test_cached_generator_exit_requires_real_destination_and_no_build_receipt(workspace, monkeypatch, tmp_path,
                                                                               operation, created):
    runtime, sec, calls, _ = workspace

    def worker(argv, **options):
        assert options["require_strong_sandbox"] and options["preinstalled_toolchain_only"]
        assert options["prefer_docker_toolchain"]
        assert argv == ["npx", "--offline", "-y", "@angular/cli@21", "new", "demo", "--skip-install"]
        assert options["sandbox_profile"] == "workspace-write"
        if created:
            (tmp_path / "demo").mkdir()
        calls.append(argv)
        return ProcessResult(argv, 0, "", "", 1, sandbox_profile="workspace-write",
                             sandbox_backend="bubblewrap", sandbox_strong=True, sandbox_network_isolated=True)

    monkeypatch.setattr(runtime.registry.process_runner, "run", worker)
    result = _call(runtime, sec, {"argv": ["npx", "-y", "@angular/cli@21", "new", "demo", "--skip-install"]},
                   operation=operation)
    assert len(calls) == 1 and result.success is created
    assert "literal_validation_receipt" not in result.metadata and "project_verification" not in result.metadata
    assert result.metadata["bootstrap_receipt"]["state"] == ("CREATED" if created else "UNCONFIRMED")
    if not created:
        assert result.metadata["retry_same_command"] is False
