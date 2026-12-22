from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace

import pytest

from kitt.core.autonomy_policy import AutonomyPolicy
from kitt.core.tool_approval import concrete_approval_action
from kitt.native.bridge import NativeCodeEngine, NativeEngineStatus
from kitt.security.capabilities import CAP_REPO_READ, CAP_REPO_WRITE
from kitt.security.context import ExecutionSecurityContext
from kitt.security.workspace_fs import WorkspaceFileSystem
from kitt.tools.registry import ToolRegistry
from kitt.validation.post_edit import GateDiagnostic, PostEditReport


@pytest.fixture
def structural_tool(tmp_path):
    registry = ToolRegistry(str(tmp_path))
    registry.policy.approval_manager = registry.approval_manager
    registry.policy.autonomy = AutonomyPolicy.preset("allow-all")
    registry.native_engine = NativeCodeEngine(str(tmp_path))
    registry.native_engine._native = None
    registry.native_engine.status = NativeEngineStatus("python", "fixture", False)
    security = ExecutionSecurityContext.create_user_context(
        workspace_id="ws", conversation_id="conversation", turn_id="turn",
        capabilities={CAP_REPO_READ, CAP_REPO_WRITE},
    )

    def call(operation="repo.edit_symbol", *, auth=security, **args):
        grant = args.pop("_grant", None)
        return registry.execute_tool(
            "kitt_runtime", {"operation": operation, "arguments": args},
            workspace_id=security.workspace_id, conversation_id=security.conversation_id,
            turn_id=security.turn_id, security_context=auth, origin="MODEL", grant=grant,
            expected_approval_id="approve" if grant else None,
        )

    try:
        yield call, registry, security
    finally:
        registry.close()


def test_local_rename_preserves_unicode_eol_signature_and_strings(structural_tool, tmp_path):
    call, registry, _ = structural_tool
    path = tmp_path / "file.py"
    original = (
        "# U+2028 in comment \u2028 remains on one Python line\r\n"
        'async def f(arg):\r\n'
        '    old = "old"  # old\r\n'
        '    return ("élan", old, arg)\r\n\r\n'
        'def g():\r\n    return "old"\r\n'
    ).encode()
    path.write_bytes(original)
    if os.name != "nt":
        path.chmod(0o755)
    result = call(symbol_id="file.py::f", action="rename_local", old_name="old", new_name="value")
    assert result.success, result.error
    output = json.loads(result.output)
    assert output["regions"] == 2
    expected = original.replace(b'    old = "old"', b'    value = "old"').replace(
        "élan\", old".encode(), "élan\", value".encode()
    )
    assert path.read_bytes() == expected
    assert result.metadata["changed_paths"] == ["file.py"]
    assert output["file_hash"] == hashlib.sha256(expected).hexdigest()
    assert output["post_edit_gate"] == {"ok": True, "checked": 1, "skipped": 0}
    assert original.decode() not in result.output
    assert registry.applier.tracker.revert_last_changeset("conversation", "ws")
    assert path.read_bytes() == original
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o755


@pytest.mark.parametrize(("action", "args", "expected"), [
    ("replace_text", {"search": "return 1", "replacement": "return 7"}, "return 7"),
    ("replace_body", {"replacement": "        value = 2\n        return value\n\n"}, "return value"),
])
def test_guarded_subregion_reuses_symbol_target_without_regenerating_header(
    structural_tool, tmp_path, action, args, expected,
):
    call, _, _ = structural_tool
    path = tmp_path / "file.py"
    header = "class C:\n    @staticmethod\n    def target() -> int:\n"
    suffix = "\n    def other(self):\n        return 1\n"
    path.write_text(header + "        return 1\n" + suffix)
    result = call(path="file.py", symbol="C::target", action=action, **args)
    assert result.success, result.error
    actual = path.read_text()
    assert actual.startswith(header) and actual.endswith(suffix)
    assert expected in actual


@pytest.mark.parametrize(("source", "args"), [
    ("def f():\n    return 1 + 1\n", {"action": "replace_text", "search": "1", "replacement": "2"}),
    ("def f():\n    return 1\n", {"action": "replace_body", "replacement": "    return 2\nprint(3)"}),
    ("def f():\n    return 1\n", {"action": "replace_body", "replacement": "    break"}),
    ("def f():\n    return 1\ndef f():\n    return 2\n", {"replacement": "def f():\n    return 3\n"}),
    ("def f():\n    old = 1\n    return lambda: old\n", {"action": "rename_local", "old_name": "old", "new_name": "x"}),
    ("def f():\n    old = 1\n    return old + global_name\n", {"action": "rename_local", "old_name": "old", "new_name": "global_name"}),
    ("def f(old=0):\n    old = 1\n    return old\n", {"action": "rename_local", "old_name": "old", "new_name": "x"}),
    ("def f():\n    old = 1\n    return locals()['old']\n", {"action": "rename_local", "old_name": "old", "new_name": "x"}),
    ("def f():\n    return 1\n", {"replacement": "syntax junk", "validate_syntax": False}),
])
def test_rejects_ambiguous_out_of_span_and_semantically_unsafe_edits(
    structural_tool, tmp_path, source, args,
):
    call, registry, _ = structural_tool
    path = tmp_path / "file.py"
    path.write_text(source)
    result = call(symbol_id="file.py::f", **args)
    assert not result.success and not result.requires_approval
    assert path.read_text() == source
    assert not registry.applier.tracker.history


@pytest.mark.parametrize("stale", [True, False])
@pytest.mark.parametrize("remember", [True, False])
def test_approval_is_exact_single_use_and_bound_to_entire_file(
    structural_tool, tmp_path, stale, remember,
):
    call, registry, security = structural_tool
    path = tmp_path / "file.py"
    initial = "def f():\n    return 1\n"
    path.write_text(initial)
    registry.policy.autonomy = AutonomyPolicy.preset("supervised")
    args = {"symbol_id": "file.py::f", "action": "replace_text", "search": "1", "replacement": "2"}
    pending = call(**args)
    assert pending.requires_approval, pending.error
    payload = pending.metadata["approval_payload"]
    assert pending.metadata["affected_paths"] == ["file.py"]
    assert pending.metadata["before_hashes"] == {"file.py": payload["expected_file_hash"]}
    action, effective, resume, resume_args = concrete_approval_action(
        pending.metadata, "kitt_runtime", {"operation": "repo.edit_symbol", "arguments": args},
    )
    assert (action, effective, resume, resume_args) == (
        "write_file", payload, "kitt_runtime", {"operation": "repo.edit_symbol", "arguments": payload},
    )
    digest = registry.policy.generate_action_hash(action, effective)
    identity = (security.turn_id, security.conversation_id, security.workspace_id)
    registry.approval_manager.register_request(*identity, digest, "approve", tool_name=action)
    grant = registry.approval_manager.issue_grant(*identity, digest, approval_id="approve")
    assert grant
    if remember:
        registry.approval_manager.remember(
            "write_file", "file.py", "allow", "workspace", workspace_id=security.workspace_id,
        )
    if stale:
        external = initial + "\n# User's external edit\n"
        path.write_text(external)
        refused = call(_grant=grant, **payload)
        assert not refused.success and "file contents changed" in refused.error
        assert path.read_text() == external
        assert not registry.approval_manager.is_nonce_used(grant.nonce)
    else:
        forged = call(_grant=replace(grant, nonce="forged"), **payload)
        assert not forged.success and "approval grant is invalid" in forged.error.lower()
        assert path.read_text() == initial
        accepted = call(_grant=grant, **payload)
        assert accepted.success, accepted.error
        assert path.read_text() == initial.replace("1", "2")
        assert registry.approval_manager.is_nonce_used(grant.nonce)
        replayed = call(_grant=grant, **payload)
        assert not replayed.success and "already consumed" in replayed.error


def test_capability_and_scope_precede_symbol_access(structural_tool, tmp_path, monkeypatch):
    call, registry, security = structural_tool
    (tmp_path / "file.py").write_text("def f():\n    return 1\n")
    def unexpected(*args):
        pytest.fail("out-of-scope source was queried")
    monkeypatch.setattr(registry.native_engine, "read_symbol", unexpected)
    denied = call(
        auth=replace(security, path_scope=frozenset({"elsewhere"})),
        symbol_id="file.py::f", replacement="def f():\n    return 3\n",
    )
    assert not denied.success and "outside the principal path scope" in denied.error
    denied = call(
        auth=replace(security, capabilities=frozenset({CAP_REPO_READ})),
        symbol_id="file.py::f", replacement="def f():\n    return 3\n",
    )
    assert not denied.success and "Capability" in denied.error
    denied = call(symbol_id="file.py::f", path="another.py", replacement="pass\n")
    assert not denied.success and "disagree" in denied.error


@pytest.mark.parametrize("relative", ["secrets/secret.py", "folder/private.pem", "alias.py"])
def test_protected_or_symlink_target_refused_before_any_source_read(
    structural_tool, tmp_path, monkeypatch, relative,
):
    call, registry, _ = structural_tool
    original = "def f():\n    return 1\n"
    path = tmp_path / relative
    path.parent.mkdir(exist_ok=True)
    real_path = path
    if relative == "alias.py":
        real_path = tmp_path / "plain.py"
        real_path.write_text(original)
        try:
            path.symlink_to(real_path)
        except OSError as exc:
            pytest.skip(f"File symlinks unavailable: {exc}")
    else:
        path.write_text(original)

    def unexpected(*args, **kwargs):
        pytest.fail("protected source was accessed")

    monkeypatch.setattr(registry.native_engine, "read_symbol", unexpected)
    monkeypatch.setattr(WorkspaceFileSystem, "read", unexpected)
    monkeypatch.setattr(WorkspaceFileSystem, "atomic_write", unexpected)
    denied = call(symbol_id=f"{relative}::f", replacement="def f():\n    return 2\n")
    assert not denied.success and not denied.requires_approval
    assert "sensitive" in denied.error or "symlink-free" in denied.error
    assert real_path.read_text() == original


def test_gate_and_journal_failure_roll_back_without_clobbering_external_edits(
    structural_tool, tmp_path, monkeypatch,
):
    call, registry, _ = structural_tool
    path = tmp_path / "file.py"
    original = "def f():\n    return 1\n"
    path.write_text(original)
    args = dict(symbol_id="file.py::f", action="replace_text", search="return 1", replacement="return 2")

    with monkeypatch.context() as patch:
        patch.setattr(registry.post_edit_validator, "validate_paths", lambda _paths: PostEditReport(
            False, 1, 0, [GateDiagnostic("file.py", "fixture-gate", False, "fixture failed")],
        ))
        rejected = call(**args)
        assert not rejected.success and "Structural edit reverted" in rejected.error
        assert path.read_text() == original

    with monkeypatch.context() as patch:
        def fail_journal(**_kwargs):
            raise OSError("fixture journal failure")
        patch.setattr(registry.applier.tracker, "record_changeset", fail_journal)
        rejected = call(**args)
        assert not rejected.success and "fixture journal failure" in rejected.error
        assert path.read_text() == original

    def changed_during_validation(_paths):
        path.write_text(original + "# external update\n")
        return PostEditReport(True, 1, 0)
    monkeypatch.setattr(registry.post_edit_validator, "validate_paths", changed_during_validation)
    rejected = call(**args)
    assert not rejected.success and "rollback refused" in rejected.error
    assert path.read_text() == original + "# external update\n"
    assert not registry.applier.tracker.history


def test_runtime_handler_defers_facade_and_structural_engine_until_needed(tmp_path):
    probe = """
import sys
from kitt.security.context import ExecutionSecurityContext
from kitt.tools.registry import ToolRegistry

registry = ToolRegistry(sys.argv[1])
try:
    assert "kitt.runtime.safe_runtime" not in sys.modules
    assert "kitt.runtime.core_runtime" not in sys.modules
    ctx = ExecutionSecurityContext.create_user_context(
        workspace_id="ws", conversation_id="conv", turn_id="turn", capabilities=set(),
    )
    result = registry.execute_tool(
        "kitt_runtime", {"operation": "runtime.capabilities", "arguments": {}},
        workspace_id="ws", conversation_id="conv", turn_id="turn", security_context=ctx,
    )
    assert result.success, result.error
    assert "kitt.runtime.safe_runtime" in sys.modules
    assert "kitt.runtime.structural_edits" not in sys.modules
finally:
    registry.close()
"""
    subprocess.run(
        [sys.executable, "-c", probe, str(tmp_path)],
        check=True, capture_output=True, timeout=10,
    )


def test_runtime_discloses_action_schema_on_request(structural_tool):
    call, _, _ = structural_tool
    result = call("runtime.capabilities", operations=["repo.edit_symbol"])
    assert result.success, result.error
    entry = json.loads(result.output)["disclosed"][0]
    assert entry["required_capability"] == CAP_REPO_WRITE
    assert entry["schema_source"] == "runtime"
    assert "rename_local" in entry["arguments"]["properties"]["action"]["enum"]
