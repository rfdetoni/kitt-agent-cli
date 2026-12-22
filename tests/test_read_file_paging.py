from __future__ import annotations

import hashlib

import pytest

from kitt.runtime.core_runtime import SafeRuntime
from kitt.security.capabilities import CAP_REPO_READ
from kitt.security.context import ExecutionSecurityContext
from kitt.tools.registry import ToolRegistry


@pytest.fixture
def read_page(tmp_path):
    registry = ToolRegistry(root_dir=str(tmp_path))
    runtime = SafeRuntime(workspace_root=tmp_path, workspace_id="ws", conversation_id="conv", tool_registry=registry)
    security = ExecutionSecurityContext.create_user_context(
        workspace_id="ws", conversation_id="conv", turn_id="t1", capabilities=frozenset({CAP_REPO_READ}),
    )

    def read(**args):
        return runtime.execute(
            "repo.read", {"path": "file.txt", **args}, turn_id="t1", origin="test", security_context=security,
        )

    try:
        yield read
    finally:
        registry.close()


@pytest.mark.parametrize("lf_only", [False, True])
def test_byte_pages_keep_line_break_modes_across_scan_boundaries(tmp_path, read_page, lf_only):
    prefix = "a" * 65535 + "\r\n" + "b" * 65533
    rest = "😀\u2028\va\fb\x1cc\x1dd\x1ee\u0085f\u2029g\rend\nlast"
    content = prefix + rest
    raw = content.encode()
    (tmp_path / "file.txt").write_bytes(raw)
    options = {"line_mode": "lf"} if lf_only else {}
    expected_lines = content.count("\n") + 1 if lf_only else len(content.splitlines())
    expected_hash = hashlib.sha256(raw).hexdigest()

    at_lf = read_page(start_byte=65536, max_bytes=1, **options)
    assert at_lf.success and at_lf.data == "\n"
    assert at_lf.metadata["start_line"] == 1
    assert at_lf.metadata["next_start_line"] == 2
    assert at_lf.metadata["total_lines"] == expected_lines
    assert at_lf.metadata["full_file_hash"] == expected_hash

    at_emoji = read_page(start_byte=len(prefix), max_bytes=6, expected_file_hash=expected_hash, **options)
    assert at_emoji.success and at_emoji.data == "😀"
    assert at_emoji.metadata["partial_line_truncated"]
    next_byte = at_emoji.metadata["next_start_byte"]
    assert next_byte == len(prefix) + 4

    at_separator = read_page(start_byte=next_byte, max_bytes=3, **options)
    assert at_separator.success and at_separator.data == "\u2028"
    assert at_separator.metadata["partial_line_truncated"] is lf_only
    assert at_separator.metadata["next_start_line"] == (None if lf_only else 3)

    tail = read_page(tail_lines=2, max_tokens=20000, **options)
    assert tail.success
    assert tail.data == ("b" * 65533 + rest if lf_only else "end\nlast")
    invalid_cursor = read_page(start_byte=len(prefix) + 1, **options)
    assert not invalid_cursor.success
    assert "UTF-8 character boundary" in invalid_cursor.error


def test_line_read_still_flags_invalid_utf8_beyond_returned_page(tmp_path, read_page):
    raw = b"first\n" + b"a" * 65536 + b"\xff"
    (tmp_path / "file.txt").write_bytes(raw)

    first = read_page(start_line=1, end_line=1)
    assert first.success and first.data == "first\n"
    assert first.metadata["encoding_lossy"]
    assert first.metadata["next_start_byte"] == 6
    assert first.metadata["full_file_hash"] == hashlib.sha256(raw).hexdigest()

    strict = read_page(start_byte=0, max_bytes=6)
    assert not strict.success
    assert "invalid start byte" in strict.error
