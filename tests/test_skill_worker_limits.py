"""Executable skill validation is shared and worker transport remains bounded."""

from types import SimpleNamespace

import pytest

from kitt.security.context import ExecutionSecurityContext
from kitt.skills.subprocess_sandbox import SubprocessSkillSandbox
from kitt.skills.validation import validate_skill_ast


def run(source, *, timeout=2):
    context = ExecutionSecurityContext.create_user_context(
        workspace_id="workspace",
        conversation_id="conversation",
        capabilities=[],
    )
    return SubprocessSkillSandbox(SimpleNamespace(), timeout_seconds=timeout).execute(
        "bounded",
        source,
        {"value": 42},
        [],
        security_context=context,
    )


def test_isolated_skill_executes_without_importing_host_runtime():
    result = run("def execute(ctx, arguments):\n    return arguments['value'] + 1")
    assert result.success, result.error
    assert result.data == 43


@pytest.mark.parametrize(
    "source", ["import os", "from . import x", "x.__class__", "open('secret')"]
)
def test_skill_validator_rejects_capability_escape(source):
    with pytest.raises(PermissionError):
        validate_skill_ast(source)


def test_oversized_worker_line_is_rejected_before_unbounded_read(monkeypatch):
    monkeypatch.setattr("kitt.skills.subprocess_sandbox._MAX_LINE_CHARS", 4096)
    result = run("def execute(ctx, arguments):\n    return 'x' * 10000")
    assert not result.success
    assert "oversized line" in result.error


def test_skill_timeout_returns_structured_error_and_reaps_worker():
    result = run("def execute(ctx, arguments):\n    while True:\n        pass", timeout=1)
    assert not result.success
    assert "timed out" in result.error


def test_concurrent_skill_workers_complete_without_fork_callback_deadlocks():
    import subprocess
    import sys

    script = """
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from kitt.security.context import ExecutionSecurityContext
from kitt.skills.subprocess_sandbox import SubprocessSkillSandbox
context = ExecutionSecurityContext.create_user_context(
    workspace_id="workspace", conversation_id="conversation", capabilities=[])
sandbox = SubprocessSkillSandbox(SimpleNamespace(), timeout_seconds=2)
def run(_):
    result = sandbox.execute("concurrent", "def execute(ctx, args): return 42", {}, [], security_context=context)
    assert result.success, result.error
    return result.data
with ThreadPoolExecutor(max_workers=4) as pool:
    assert list(pool.map(run, range(8))) == [42] * 8
"""
    subprocess.run([sys.executable, "-I", "-c", script], check=True, timeout=10)


def test_skill_process_rpc_uses_host_argv_contract_and_inherited_authority():
    from kitt.runtime.models import SafeRuntimeResult
    from kitt.security.capabilities import CAP_PROCESS_RUN

    calls = []

    def execute(operation, arguments, *, origin, security_context):
        calls.append((operation, arguments, origin, security_context.capabilities))
        return SafeRuntimeResult(True, operation, data="done")

    context = ExecutionSecurityContext.create_user_context(
        workspace_id="workspace", conversation_id="conversation", capabilities=[CAP_PROCESS_RUN]
    )
    sandbox = SubprocessSkillSandbox(SimpleNamespace(execute=execute), timeout_seconds=2)
    result = sandbox.execute(
        "process",
        "def execute(ctx, args): return ctx.run_process(['echo', 'ok'])",
        {},
        [CAP_PROCESS_RUN],
        security_context=context,
    )
    assert result.success, result.error
    assert result.data == "done"
    assert calls == [
        ("process.run", {"argv": ["echo", "ok"]}, "MODEL", frozenset({CAP_PROCESS_RUN}))
    ]
