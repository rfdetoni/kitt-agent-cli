from __future__ import annotations

import os

import pytest

from kitt.core.autonomy_policy import AutonomyPolicy
from kitt.core.turn_events import ApprovalRequired, ToolCompleted, TurnBlocked
from kitt.domain.providers import ShellResponse
from kitt.goals.executor import GoalStepExecutor
from kitt.runtime.safe_runtime import SafeRuntime
from kitt.security.capabilities import CAP_PROCESS_RUN, CAP_REPO_READ, CAP_REPO_SEARCH, CAP_REPO_WRITE
from kitt.security.external_files import EXTERNAL_FILE_WRITE_TOOL
from kitt.security.context import ExecutionSecurityContext
from kitt.security.workspace_scope import WORKSPACE_SCOPE_REQUIRED
from kitt.tools.registry import ToolRegistry
from tests.test_shell_wire import Client, run_turn, shell_execution  # noqa: F401


needs_external_files = pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "O_NOFOLLOW") or os.geteuid() == 0,
    reason="Exact host file IO intentionally requires a non-root POSIX account",
)


@pytest.fixture
def scoped_runtime(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    outside = tmp_path / "other"
    outside.mkdir()
    file = outside / "notes.txt"
    file.write_text("should not be returned")
    registry = ToolRegistry(str(root))
    registry.policy.autonomy = AutonomyPolicy.preset("autonomous")
    try:
        yield SafeRuntime(root, "ws", "conv", tool_registry=registry), file
    finally:
        registry.close()


def assert_scope_question(result, display):
    assert not result.success
    assert not result.requires_approval
    assert result.metadata["failure_kind"] == WORKSPACE_SCOPE_REQUIRED
    assert result.metadata["retry_same_command"] is False
    assert display in result.error
    assert "Do you want to select" in result.error
    assert "/workspace" in result.error
    assert "should not be returned" not in result.error


@pytest.mark.parametrize(
    "operation,extras",
    [("repo.list", {}), ("repo.search", {"query": "should"})],
)
def test_runtime_prompts_for_exact_outside_path_without_reading_or_writing(
    scoped_runtime, operation, extras,
):
    runtime, file = scoped_runtime
    result = runtime.execute(
        operation, {"path": str(file), **extras},
        effective_capabilities={CAP_REPO_READ, CAP_REPO_SEARCH, CAP_REPO_WRITE},
    )

    assert_scope_question(result, repr(str(file)))
    assert file.read_text() == "should not be returned"


def test_child_scope_cannot_be_widened_by_autonomy(scoped_runtime):
    runtime, _ = scoped_runtime
    child = ExecutionSecurityContext(
        "ws", "conv", "turn", "MODEL", "CHILD", "child",
        frozenset({CAP_REPO_READ}), "trace", path_scope=frozenset({"src"}),
    )
    result = runtime.execute(
        "repo.read", {"path": "../other/notes.txt"},
        security_context=child,
    )
    assert_scope_question(result, "'../other/notes.txt'")
    assert child.path_scope == frozenset({"src"})


@pytest.mark.parametrize("operation", ["repo.read", "repo.search", "repo.list"])
def test_symlink_parent_prompts_without_following_external_target(
    scoped_runtime, operation,
):
    runtime, file = scoped_runtime
    link = runtime.root / "shortcut"
    try:
        link.symlink_to(file.parent, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    args = {"path": "shortcut/notes.txt"}
    if operation == "repo.search":
        args["query"] = "should"
    result = runtime.execute(
        operation, args, effective_capabilities={CAP_REPO_READ, CAP_REPO_SEARCH},
    )
    assert_scope_question(result, "'shortcut/notes.txt'")
    assert "symlink" in result.error


def test_batch_aborts_before_first_read_for_external_target(scoped_runtime, monkeypatch):
    runtime, file = scoped_runtime

    def forbidden(*args, **kwargs):
        pytest.fail("No batch row should run before validation")

    monkeypatch.setattr(runtime, "_op_repo_read", forbidden)
    result = runtime.execute("repo.batch_read", {
        "calls": [
            {"id": "inside", "operation": "repo.read", "arguments": {"path": "notes.txt"}},
            {"id": "outside", "operation": "repo.read", "arguments": {"path": str(file)}},
        ],
    }, effective_capabilities={CAP_REPO_READ})
    assert not result.success and not result.requires_approval
    assert result.metadata["failure_kind"] == "EXTERNAL_FILE_READER_REQUIRED"
    assert repr(str(file)) in result.error
    assert "No approval is needed" in result.error


def _user():
    return ExecutionSecurityContext.create_user_context(
        "ws", "conv", "turn", capabilities={CAP_REPO_READ, CAP_REPO_WRITE},
    )


@needs_external_files
def test_external_regular_read_does_not_require_approval(scoped_runtime):
    runtime, file = scoped_runtime
    result = runtime.execute("repo.read", {"path": str(file)}, security_context=_user())
    assert result.success, result.error
    assert not result.requires_approval
    assert result.data == "should not be returned"
    assert result.context_handles == []


def _approve(runtime, requested):
    broker = runtime.registry.approval_manager
    digest = runtime.registry.policy.generate_action_hash(EXTERNAL_FILE_WRITE_TOOL, requested.approval_payload)
    request = broker.register_request(
        "turn", "conv", "ws", digest, "external-test", tool_name=EXTERNAL_FILE_WRITE_TOOL,
    )
    return broker.issue_grant("turn", "conv", "ws", digest, approval_id=request.approval_id)


@needs_external_files
def test_external_write_requires_first_approval_then_remembers_only_exact_file(scoped_runtime):
    runtime, file = scoped_runtime
    file = file.rename(file.with_name("[x].txt"))
    other = file.with_name("x.txt")
    other.write_text("unrelated")
    broker = runtime.registry.approval_manager
    broker.remember("write_file", "**", "allow", workspace_id="ws")
    broker.remember(EXTERNAL_FILE_WRITE_TOOL, "**", "allow", workspace_id="ws",
                    executable_identity="USER:user_root")
    args = {"path": str(file), "content": "once approved"}
    context = _user()
    request = runtime.execute("repo.write_file", args, turn_id="turn", security_context=context)
    assert request.requires_approval and not request.success
    assert request.approval_action == EXTERNAL_FILE_WRITE_TOOL
    assert "only this exact file" in request.error
    assert file.read_text() == "should not be returned"

    grant = _approve(runtime, request)
    approval = runtime.registry.execute_tool(
        EXTERNAL_FILE_WRITE_TOOL, request.approval_payload, turn_id="turn",
        conversation_id="conv", workspace_id="ws", grant=grant, security_context=context,
    )
    assert approval.success, approval.error
    assert file.read_text() == "once approved"

    again = runtime.execute(
        "repo.write_file", {**args, "content": "remembered"}, security_context=context,
    )
    assert again.success, again.error
    assert file.read_text() == "remembered"

    unrelated = runtime.execute(
        "repo.write_file", {**args, "path": str(other)}, security_context=context,
    )
    assert unrelated.requires_approval
    assert other.read_text() == "unrelated"
    assert broker.check_remembered(
        EXTERNAL_FILE_WRITE_TOOL, str(file), workspace_id="other", executable_identity="USER:user_root",
    ) is None
    assert broker.check_remembered(
        EXTERNAL_FILE_WRITE_TOOL, str(file), workspace_id="ws", executable_identity="USER:other",
    ) is None


def test_external_links_and_credentials_remain_protected(scoped_runtime):
    runtime, file = scoped_runtime
    settings = file.parent / ".m2" / "settings.xml"
    settings.parent.mkdir()
    settings.write_text("password")
    link = file.with_name("link.txt")
    try:
        link.symlink_to(file)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    for path in (settings, link):
        result = runtime.execute("repo.read", {"path": str(path)}, security_context=_user())
        assert not result.success and not result.requires_approval
        assert result.data in ("", None)
    assert settings.read_text() == "password"


def test_literal_outside_shell_access_surfaces_operator_question_and_stops(
    tmp_path, shell_execution,  # noqa: F811
):
    root = tmp_path / "project"
    root.mkdir()
    file = tmp_path / "external note.txt"
    file.write_text("should not be returned")
    response = ShellResponse(f"find '{file.parent.as_posix()}' -name '*.txt' 2>&1")
    client = Client([response, ShellResponse('final_response "This must not run"')])

    events = run_turn(root, client, prompt="Read that note.")
    result = next(event for event in events if isinstance(event, ToolCompleted))
    blocked = next(event for event in events if isinstance(event, TurnBlocked))
    assert result.metadata["failure_kind"] == WORKSPACE_SCOPE_REQUIRED
    assert not result.success
    assert repr(str(file.parent)) in blocked.reason
    assert "Do you want to select" in blocked.reason
    assert "should not be returned" not in blocked.reason
    assert not any(isinstance(event, ApprovalRequired) for event in events)
    assert len(client.requests) == 1
    assert GoalStepExecutor._blocked_category(blocked.reason) == "POLICY"


@needs_external_files
@pytest.mark.parametrize("compound", [False, True])
def test_literal_external_file_read_is_brokered_without_asking(
    tmp_path, shell_execution, monkeypatch, compound,  # noqa: F811
):
    from kitt.tools.process_runner import ProcessRunner
    from kitt.runtime.process_lifecycle import ManagedProcessManager

    def no_subprocess(*args, **kwargs):
        pytest.fail("External shell reads must not spawn a process")

    monkeypatch.setattr(ProcessRunner, "run", no_subprocess)
    monkeypatch.setattr(ManagedProcessManager, "run_shell", no_subprocess)
    root = tmp_path / "project"
    root.mkdir()
    file = tmp_path / "external note.txt"
    file.write_text("should be returned by the broker")
    script = (f"ls '{file}' && cat '{file}' | head -30"
              if compound else f"head '{file}'")
    client = Client([ShellResponse(script), ShellResponse('final_response "Read the note."')])
    events = run_turn(root, client, prompt="Read the external note.")
    result = next(event for event in events if isinstance(event, ToolCompleted))
    assert result.success, result.error
    assert result.metadata["external_file"] is True
    assert result.output == (f"{file}\n" if compound else "") + "should be returned by the broker"
    assert not any(isinstance(event, (TurnBlocked, ApprovalRequired)) for event in events)


def _process_user():
    return ExecutionSecurityContext.create_user_context(
        "ws", "conv", "turn", capabilities={CAP_PROCESS_RUN, CAP_REPO_READ, CAP_REPO_WRITE},
    )


@needs_external_files
@pytest.mark.parametrize("operation", ["process.run", "sandbox.run"])
def test_compound_exact_external_read_uses_broker_and_head_bound(scoped_runtime, monkeypatch, operation):
    runtime, file = scoped_runtime
    file = file.rename(file.with_name("package.json"))
    file.write_text("".join(f"line{i}\n" for i in range(1, 41)))
    def denied(*args, **kwargs):
        pytest.fail("Brokered read must never invoke subprocess")
    monkeypatch.setattr(runtime.registry.process_runner, "run", denied)
    result = runtime.execute(
        operation,
        {"argv": ["sh", "-c", f"ls '{file}' && cat '{file}' | head -30"], "shell_session": True},
        security_context=_process_user(),
    )
    assert result.success, result.error
    assert not result.requires_approval
    assert result.metadata["external_file"] is True
    assert result.metadata["external_read_count"] == 2
    assert result.data == f"{file}\n" + "".join(f"line{i}\n" for i in range(1, 31))
    assert "line31" not in result.data


@needs_external_files
def test_native_registry_compound_read_and_protected_paths(scoped_runtime, monkeypatch):
    runtime, file = scoped_runtime
    protected = file.parent / ".env"
    protected.write_text("SECRET=private")
    link = file.parent / "symlink.txt"
    link.symlink_to(file)
    def denied(*args, **kwargs):
        pytest.fail("Brokered read must never invoke subprocess")
    monkeypatch.setattr(runtime.registry.process_runner, "run", denied)
    for target in (file, protected, link):
        result = runtime.registry.execute_tool(
            "run_command", {"argv": ["sh", "-c", f"ls '{target}' && cat '{target}' | head -n 30"]},
            turn_id="turn", conversation_id="conv", workspace_id="ws", security_context=_process_user(),
        )
        if target == file:
            assert result.success and "should not be returned" in result.output
        else:
            assert not result.success and not result.requires_approval
            assert result.output == ""
            assert "SECRET=private" not in result.error
    assert protected.read_text() == "SECRET=private"


@needs_external_files
def test_external_path_separator_cannot_alias_a_protected_file(scoped_runtime):
    runtime, file = scoped_runtime
    protected = file.parent / "subdir" / ".docker" / "config.json"
    protected.parent.mkdir(parents=True)
    protected.write_text("private credentials")
    alias = str(protected).replace("/.docker/", "\\.docker/")
    for operation, extra in (("repo.read", {}), ("repo.write_file", {"content": "bad"})):
        result = runtime.execute(
            operation, {"path": alias, **extra}, security_context=_process_user(),
        )
        assert not result.success and not result.requires_approval
        assert "private credentials" not in str(result.data)
    result = runtime.execute("process.run", {"argv": ["cat", alias]}, security_context=_process_user())
    assert not result.success and not result.requires_approval
    assert "private credentials" not in str(result.data)
    assert protected.read_text() == "private credentials"


@needs_external_files
def test_external_shell_read_requires_read_capability_and_unscoped_principal(scoped_runtime):
    runtime, file = scoped_runtime
    for context in (
        ExecutionSecurityContext.create_user_context("ws", "conv", "turn", capabilities={CAP_PROCESS_RUN}),
        ExecutionSecurityContext("ws", "conv", "turn", "MODEL", "CHILD", "child",
                                 frozenset({CAP_PROCESS_RUN, CAP_REPO_READ}), "trace", path_scope=frozenset({"src"})),
    ):
        result = runtime.execute("process.run", {"argv": ["cat", str(file)]}, security_context=context)
        assert not result.success and result.data == ""
        assert not result.requires_approval


@pytest.mark.parametrize("script", [
    "cat {file} > {file}",
    "cat {file} && printf x > {file}",
    "cat {file} | tee {file}",
    "cat {file} || cat {file}",
    'cat "$(printf {file})"',
    "cat {file} | head -30 && touch {file}",
    "ls {file} && cat local.py",
    "cat {file}; cat {file}",
    "cat {file} | head -30 &&",
    "cat {file} | head -n 30 {file}",
])
def test_external_shell_read_parser_never_brokers_nonliteral_or_mutating_scripts(scoped_runtime, script):
    from kitt.security.external_files import external_read_plan
    runtime, file = scoped_runtime
    assert external_read_plan(runtime.root, {"argv": ["sh", "-c", script.format(file=file)]}) is None
    assert file.read_text() == "should not be returned"


@pytest.mark.parametrize("argv", [
    ["find", "/", "-name", "@angular", "-type", "d"],
    ["sh", "-c", "find / -name @angular -type d 2>/dev/null | head -5"],
    ["sh", "-c", 'find "$HOME" -name package.json | head -5'],
])
def test_broad_find_gets_targeted_guidance_without_running_or_asking(scoped_runtime, monkeypatch, argv):
    runtime, _ = scoped_runtime
    def denied(*args, **kwargs):
        pytest.fail("Broad search must not launch any subprocess")
    monkeypatch.setattr(runtime.registry.process_runner, "run", denied)
    result = runtime.execute("process.run", {"argv": argv}, security_context=_process_user())
    assert not result.success and not result.requires_approval
    assert result.metadata["failure_kind"] == "BROAD_FILESYSTEM_SEARCH"
    assert result.metadata["retry_same_command"] is False
    assert "known project/dependency directory" in result.error
    assert "Do you want to select" not in result.error


def test_scoped_find_is_not_rejected_by_broad_scan_guard(scoped_runtime):
    from kitt.security.workspace_scope import check_requested_workspace_paths
    runtime, _ = scoped_runtime
    check_requested_workspace_paths(runtime.root, "process.run",
                                    {"argv": ["sh", "-c", "find . -name package.json | head -5"]})


@needs_external_files
def test_external_write_native_turn_approval_is_durable_and_exact(tmp_path):
    from kitt.composition.turn import build_turn_processor
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_events import TurnCompleted
    from kitt.domain.tool_protocol import format_tool_call_bridge
    from kitt.history.database import HistoryDatabase
    from kitt.history.service import HistoryService
    from kitt.tools.approval import ApprovalManager

    root = tmp_path / "project"
    root.mkdir()
    file = tmp_path / "external note.txt"
    other = tmp_path / "neighbor.txt"
    file.write_text("original")
    other.write_text("neighbor")
    db = HistoryDatabase(str(root))
    history = HistoryService(str(root), db=db, persistence_enabled=True)
    conv = history.repo.create_conversation(history.workspace_id, "external write fixture")["id"]
    cfg = RuntimeConfig(history_enabled=True, persistence_enabled=True, semantic_mode="local")

    def request(path, content):
        return format_tool_call_bridge("kitt_runtime", {
            "operation": "repo.write_file", "arguments": {"path": str(path), "content": content},
        }, "external_write")

    def processor_for(*outputs):
        client = Client(list(outputs), wire_format="json")
        processor = build_turn_processor(
            root_dir=str(root), execution_client=client, history_service=history, config=cfg,
        )
        for profile in processor.router.config.profiles.values():
            profile.wire_format = "json"
            profile.supports_grammar = False
        manager = ApprovalManager(db=db, workspace_id=processor.workspace_id)
        processor.registry.approval_manager = manager
        processor.registry.policy.approval_manager = manager
        return processor, manager

    def run(processor, identifier, target):
        prompt = f"Implement a file edit: write new text to {target}."
        history.repo.save_message(conv, identifier, "user", prompt)
        return list(processor.run_turn(TurnCommand(conv, prompt, turn_id=identifier)))

    processor, manager = processor_for(request(file, "approved"))
    try:
        events = run(processor, "external_first", file)
        approval = next((event for event in events if isinstance(event, ApprovalRequired)), None)
        assert approval is not None, events[-5:]
        assert approval.tool_name == EXTERNAL_FILE_WRITE_TOOL
        assert approval.args["path"] == str(file)
        assert file.read_text() == "original"
        grant = manager.issue_grant(
            approval.turn_id, conv, approval.workspace_id, approval.action_hash,
            approval_id=approval.approval_request_id,
        )
        resumed = list(processor.continue_turn(approval.turn_id, grant))
        assert any(isinstance(event, TurnCompleted) for event in resumed), resumed
        assert file.read_text() == "approved"
    finally:
        processor.close()
        processor.registry.close()

    processor, _ = processor_for(request(file, "remembered"), "Updated.", request(other, "no"))
    try:
        events = run(processor, "external_same", file)
        assert not any(isinstance(event, ApprovalRequired) for event in events)
        assert file.read_text() == "remembered", events
        events = run(processor, "external_other", other)
        assert any(isinstance(event, ApprovalRequired) for event in events), events
        assert other.read_text() == "neighbor"
    finally:
        processor.close()
        processor.registry.close()
        db.close()


@needs_external_files
def test_native_external_approval_invalidated_if_file_changes(scoped_runtime):
    runtime, file = scoped_runtime
    context = _user()
    result = runtime.execute(
        "repo.write_file", {"path": str(file), "content": "unapproved overwrite"},
        turn_id="turn", security_context=context,
    )
    assert result.requires_approval
    grant = _approve(runtime, result)
    file.write_text("user changed the file while approval was pending")
    resumed = runtime.registry.execute_tool(
        EXTERNAL_FILE_WRITE_TOOL, result.approval_payload, turn_id="turn",
        conversation_id="conv", workspace_id="ws", grant=grant, security_context=context,
    )
    assert not resumed.success
    assert "changed since approval" in resumed.error
    assert file.read_text() == "user changed the file while approval was pending"
    assert runtime.registry.approval_manager.check_remembered(
        EXTERNAL_FILE_WRITE_TOOL, str(file), workspace_id="ws", executable_identity="USER:user_root",
    ) is None
