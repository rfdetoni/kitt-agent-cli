from __future__ import annotations

import hashlib
import json
import os
import random
from pathlib import Path
from unittest.mock import patch

import pytest

from kitt.domain.shell_facade import (
    ShellFacadeError, parse_shell_action, shell_grammar,
)
from kitt.runtime.safe_runtime import SafeRuntime
from kitt.security.capabilities import CAP_REPO_READ, CAP_REPO_SEARCH
from kitt.security.context import ExecutionSecurityContext
from kitt.security.workspace_fs import WorkspaceFileSystem
from kitt.security.workspace_mutations import list_entries
from kitt.tools.registry import ToolRegistry


@pytest.mark.parametrize("value", [None, b"ls", 123, {}, [], True, "", "echo \x00", "echo \ud800"])
def test_invalid_shell_text_is_rejected(value):
    with pytest.raises(ShellFacadeError):
        parse_shell_action(value)


def test_shell_fuzz_is_total_and_never_spawns():
    generator = random.Random(731_2026)
    alphabet = "ab 012-_'\";|&$()`<>\\/*?[]\n\r\t\x00é\u2028\ud800"
    with patch("subprocess.Popen", side_effect=AssertionError("parsing must not spawn")):
        for _ in range(10000):
            text = "".join(generator.choice(alphabet) for _ in range(generator.randrange(100)))
            try:
                action = parse_shell_action(text)
            except ShellFacadeError:
                continue
            assert action.operation == "process.run"
            assert action.arguments["argv"] == ["sh", "-c", text]


@pytest.fixture
def runtime(tmp_path):
    registry = ToolRegistry(root_dir=str(tmp_path))
    try:
        yield SafeRuntime(tmp_path, "ws", "conv", tool_registry=registry)
    finally:
        registry.close()


def execute(runtime, action, **kwargs):
    operation, arguments = action
    return runtime.execute(operation, arguments,
                           effective_capabilities={CAP_REPO_READ, CAP_REPO_SEARCH}, **kwargs)



@pytest.mark.parametrize("command,expected,start,end", [
    (('repo.read', {'line_mode': 'lf', 'limit_lines': 100, 'path': 'data', 'max_tokens': 800}), "one\r\ntwo\u2028still two\nthree", 1, 3),
    (('repo.read', {'line_mode': 'lf', 'limit_lines': 1, 'path': 'data', 'max_tokens': 800}), "one\r\n", 1, 1),
    (('repo.read', {'line_mode': 'lf', 'tail_lines': 1, 'path': 'data', 'max_tokens': 800}), "three", 3, 3),
    (('repo.read', {'line_mode': 'lf', 'tail_lines': 2, 'path': 'data', 'max_tokens': 800}), "two\u2028still two\nthree", 2, 3),
    (('repo.read', {'line_mode': 'lf', 'tail_lines': 0, 'path': 'data', 'max_tokens': 800}), "", 4, 3),
    (('repo.read', {'line_mode': 'lf', 'limit_lines': 0, 'path': 'data', 'max_tokens': 800}), "", 1, 0),
    (('repo.read', {'line_mode': 'lf', 'start_line': 2, 'end_line': 2, 'path': 'data', 'max_tokens': 800}), "two\u2028still two\n", 2, 2),
])
def test_read_ranges_are_real_lf_ranges(runtime, tmp_path, command, expected, start, end):
    content = "one\r\ntwo\u2028still two\nthree".encode()
    (tmp_path / "data").write_bytes(content)
    result = execute(runtime, command)
    assert result.success, result.error
    assert result.data == expected
    assert result.metadata["start_line"] == start
    assert result.metadata["end_line"] == end
    assert result.metadata["full_file_hash"] == hashlib.sha256(content).hexdigest()


@pytest.mark.parametrize("content,count", [(b"", 0), (b"a", 0), (b"a\nb", 1),
    (b"a\r\nb\r\n", 2), (b"\x00\xff\n", 1), ("a\u2028b\n".encode(), 1)])
def test_wc_counts_lf_not_preview_or_unicode_splitlines(runtime, tmp_path, content, count):
    (tmp_path / "data").write_bytes(content)
    result = execute(runtime, ('repo.read', {'count_lines': True, 'path': 'data', 'max_tokens': 800}))
    assert result.success, result.error
    assert result.data == f"{count} data"
    assert result.metadata["newline_count"] == count
    assert result.metadata["full_file_hash"] == hashlib.sha256(content).hexdigest()


def test_reader_budget_and_file_ceiling_remain_enforced(runtime, tmp_path):
    (tmp_path / "data").write_text("é" * 5000)
    result = execute(runtime, ('repo.read', {'line_mode': 'lf', 'tail_lines': 1, 'path': 'data', 'max_tokens': 800}))
    assert result.success
    assert len(result.data.encode()) <= 800 * 4
    assert result.metadata["partial_line_truncated"]
    (tmp_path / "huge").write_bytes(b"\n" * (8 * 1024 * 1024 + 1))
    result = execute(runtime, ('repo.read', {'count_lines': True, 'path': 'huge', 'max_tokens': 800}))
    assert not result.success
    assert "exceeds" in result.error


def test_find_filters_before_result_cap_and_skips_protected_paths(runtime, tmp_path):
    for index in range(501):
        (tmp_path / f"a{index:03}.txt").touch()
    (tmp_path / "z.py").touch()
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "secret.py").touch()
    (tmp_path / ".env.private").touch()
    result = execute(runtime, ('repo.list', {'recursive': True, 'include_root': True, 'name_pattern': '*.py', 'entry_type': 'file', 'path': '.', 'max_tokens': 800, 'limit': 100, 'depth': 32}))
    assert result.success, result.error
    assert [entry["path"] for entry in result.data["entries"]] == ["z.py"]
    assert not result.data["truncated"]


def test_listing_detects_overflow_at_maximum_limit(runtime, tmp_path):
    for index in range(501):
        (tmp_path / f"file{index:03}").touch()
    result = runtime.execute("repo.list", {"limit": 500}, effective_capabilities={CAP_REPO_READ})
    assert result.success
    assert len(result.data["entries"]) == 500
    assert result.data["truncated"]


def test_raw_listing_work_is_bounded_before_filtering(tmp_path):
    for index in range(15):
        (tmp_path / f".env.{index}").touch()
    page = WorkspaceFileSystem(tmp_path).scan_directory(limit=4)
    assert page == {"entries": [], "truncated": True, "scanned": 4}


def test_find_includes_root_and_traverses_nonmatching_directories(runtime, tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "inner").mkdir()
    (tmp_path / "src" / "inner" / "yes.py").touch()
    result = execute(runtime, ('repo.list', {'recursive': True, 'include_root': True, 'name_pattern': '*.py', 'entry_type': 'file', 'path': 'src', 'max_tokens': 800, 'limit': 100, 'depth': 32}))
    assert result.success
    assert result.data["entries"][0]["path"] == "src/inner/yes.py"
    root = execute(runtime, ('repo.list', {'recursive': True, 'include_root': True, 'entry_type': 'directory', 'path': 'src', 'max_tokens': 800, 'limit': 100, 'depth': 32}))
    assert root.data["entries"][0]["path"] == "src"
    file_root = execute(runtime, ('repo.list', {'recursive': True, 'include_root': True, 'entry_type': 'file', 'path': 'src/inner/yes.py', 'max_tokens': 800, 'limit': 100, 'depth': 32}))
    assert len(file_root.data["entries"]) == 1


def test_scoped_literal_grep_applies_scope_before_caps(runtime, tmp_path):
    (tmp_path / "outside").write_text("needle\n" * 600)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "file").write_text(" Needle \nneedle\n")
    (tmp_path / "src" / "sub").mkdir()
    (tmp_path / "src" / "sub" / "file").write_text("Needle\n")
    result = execute(runtime, ('repo.search', {'regex': False, 'case_sensitive': False, 'recursive': False, 'view': 'matches', 'context_lines': 0, 'query': ' Needle ', 'path': 'src', 'max_tokens': 800, 'max_results': 100}))
    assert result.success, result.error
    assert [(hit["path"], hit["line"]) for hit in result.data["hits"]] == [("src/file", 1)]
    recursive = execute(runtime, ('repo.search', {'regex': False, 'case_sensitive': True, 'recursive': True, 'view': 'matches', 'context_lines': 0, 'query': 'Needle', 'path': 'src', 'max_tokens': 800, 'max_results': 100, 'depth': 32}))
    assert recursive.success
    assert {hit["path"] for hit in recursive.data["hits"]} == {"src/file", "src/sub/file"}
    literal = execute(runtime, ('repo.search', {'regex': False, 'case_sensitive': True, 'recursive': False, 'view': 'matches', 'context_lines': 0, 'query': 'N.*e', 'path': 'src', 'max_tokens': 800, 'max_results': 100}))
    assert literal.success and not literal.data["hits"]


def test_search_reports_skipped_binary_and_oversized_files(runtime, tmp_path):
    (tmp_path / "binary").write_bytes(b"\x00needle")
    (tmp_path / "huge").write_bytes(b"n" * (512 * 1024 + 1))
    result = execute(runtime, ('repo.search', {'regex': False, 'case_sensitive': True, 'recursive': False, 'view': 'matches', 'context_lines': 0, 'query': 'needle', 'path': '.', 'max_tokens': 800, 'max_results': 100}))
    assert result.success
    assert not result.data["complete_file_scan"]
    assert result.data["omitted_matches"] >= 1


def test_capabilities_and_path_containment_use_existing_runtime(runtime, tmp_path):
    (tmp_path / "allowed").mkdir()
    (tmp_path / "allowed" / "yes").write_text("needle\n")
    (tmp_path / "denied").mkdir()
    (tmp_path / "denied" / "secret").write_text("needle\n")
    security = ExecutionSecurityContext(
        workspace_id="ws", conversation_id="conv", turn_id="t", origin="USER",
        principal_type="USER", principal_id="user",
        capabilities=frozenset({CAP_REPO_READ, CAP_REPO_SEARCH}), path_scope=frozenset({"allowed"}),
        trace_id="repo-scope-test",
    )
    for operation, arguments in [("repo.list", {"path": "denied"}),
                                 ("repo.read", {"path": "denied/secret"}),
                                 ("repo.search", {"query": "needle", "path": "denied"})]:
        assert not runtime.execute(operation, arguments, security_context=security,
                                   effective_capabilities={CAP_REPO_READ, CAP_REPO_SEARCH}).success
        assert not runtime.execute(operation, arguments, effective_capabilities=set()).success
    for operation, arguments in [("repo.list", {"path": ".", "recursive": True, "entry_type": "file"}),
                                 ("repo.search", {"query": "needle", "path": ".", "recursive": True})]:
        result = runtime.execute(operation, arguments, security_context=security,
                                 effective_capabilities={CAP_REPO_READ, CAP_REPO_SEARCH})
        assert result.success, result.error
        rows = result.data.get("entries", result.data.get("hits"))
        assert rows and all(row["path"].startswith("allowed/") for row in rows)



def test_symlink_escape_and_missing_files_fail_closed(runtime, tmp_path):
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    try:
        (outside / "secret").write_text("secret\n")
        try:
            (tmp_path / "link").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation unavailable")
        for text in [('repo.read', {'line_mode': 'lf', 'limit_lines': 100, 'path': 'link/secret', 'max_tokens': 800}), ('repo.read', {'count_lines': True, 'path': 'link/secret', 'max_tokens': 800}), ('repo.search', {'regex': False, 'case_sensitive': True, 'recursive': False, 'view': 'matches', 'context_lines': 0, 'query': 'secret', 'path': 'link', 'max_tokens': 800, 'max_results': 100}), ('repo.list', {'recursive': True, 'include_root': True, 'path': 'link', 'max_tokens': 800, 'limit': 100, 'depth': 32}), ('repo.read', {'line_mode': 'lf', 'limit_lines': 100, 'path': 'missing', 'max_tokens': 800})]:
            result = execute(runtime, text)
            assert not result.success, text
    finally:
        (outside / "secret").unlink()
        outside.rmdir()


def test_repository_read_operations_do_not_spawn(runtime, tmp_path):
    (tmp_path / "data").write_text("needle\n")
    actions = [("repo.list", {"path": "."}), ("repo.read", {"path": "data"}),
               ("repo.search", {"query": "needle", "path": "data"})]
    with patch("subprocess.Popen", side_effect=AssertionError("no model process execution")):
        for action in actions:
            result = execute(runtime, action)
            assert result.success, result.error



def test_depth_limit_is_visible_not_silently_complete(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "b").mkdir()
    result = list_entries(WorkspaceFileSystem(tmp_path), depth=2)
    assert result["truncated"]


@pytest.mark.parametrize("argument", ["limit_lines", "tail_lines"])
def test_read_batch_preserves_its_smaller_line_ceiling(runtime, tmp_path, argument):
    (tmp_path / "data").write_text("line\n" * 250)
    result = runtime.execute("repo.batch_read", {"calls": [{
        "id": "read", "operation": "repo.read",
        "arguments": {"path": "data", argument: 201},
    }]}, effective_capabilities={CAP_REPO_READ})
    assert not result.success
    assert result.error == "read limits exceeded"


def test_scoped_search_never_calls_a_partial_scan_complete(runtime, tmp_path):
    (tmp_path / "data").write_text("needle\n" * 10)
    result = runtime.execute("repo.search", {
        "query": "needle", "path": "data", "max_results": 1,
    }, effective_capabilities={CAP_REPO_SEARCH})
    assert result.success
    assert len(result.data["hits"]) == 1
    assert result.data["result_limit_hit"]
    assert not result.data["complete_file_scan"]


def test_scoped_search_bounds_and_marks_long_utf8_lines(runtime, tmp_path):
    (tmp_path / "data").write_text("é" * 120 + "needle" + "é" * 120)
    result = runtime.execute("repo.search", {
        "query": "needle", "path": "data", "max_tokens": 64,
    }, effective_capabilities={CAP_REPO_SEARCH})
    assert result.success
    assert result.data["estimated_tokens"] <= 64
    assert result.data["hits"][0]["text_truncated"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory descriptor containment")
def test_directory_swap_cannot_redirect_scandir_outside(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "src"
    source.mkdir()
    (source / "inside").touch()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").touch()
    scan = os.scandir

    def swap_and_scan(descriptor):
        assert isinstance(descriptor, int)
        source.rename(workspace / "original")
        source.symlink_to(outside, target_is_directory=True)
        return scan(descriptor)

    monkeypatch.setattr(os, "scandir", swap_and_scan)
    page = WorkspaceFileSystem(workspace).scan_directory("src")
    assert [entry["path"] for entry in page["entries"]] == ["src/inside"]


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="Linux descriptor accounting")
def test_directory_scan_closes_descriptors_on_failure(tmp_path):
    before = len(os.listdir("/proc/self/fd"))
    with patch("os.scandir", side_effect=OSError("scan failed")):
        for unused in range(50):
            with pytest.raises(OSError, match="scan failed"):
                WorkspaceFileSystem(tmp_path).scan_directory()
    assert len(os.listdir("/proc/self/fd")) == before


def test_shell_grammar_accepts_unix_syntax():
    from tests.test_constrained_decoding import _Gbnf
    matcher = _Gbnf(shell_grammar())
    for sample in ("wc file", "sed '1,2p' file", "printf x | cat > result"):
        assert matcher.match(json.dumps({"type": "shell", "content": sample}))
    assert not matcher.match("printf x\x00")
