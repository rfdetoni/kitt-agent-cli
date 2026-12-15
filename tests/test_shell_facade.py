from __future__ import annotations

import ast
import hashlib
import inspect
import json
import os
import random
from pathlib import Path
from unittest.mock import patch

import pytest

from kitt.domain import shell_facade
from kitt.domain.shell_facade import (
    SPEC, ShellFacadeError, parse_shell_action, shell_contract, shell_grammar,
    shell_reference,
)
from kitt.runtime.operations import OPERATION_SPECS
from kitt.runtime.safe_runtime import SafeRuntime
from kitt.security.capabilities import CAP_REPO_READ, CAP_REPO_SEARCH
from kitt.security.context import ExecutionSecurityContext
from kitt.security.workspace_fs import WorkspaceFileSystem
from kitt.security.workspace_mutations import list_entries
from kitt.tools.registry import ToolRegistry


@pytest.mark.parametrize("text,operation,subset,numbered", [
    ("ls", "repo.list", {"path": "."}, False),
    ("ls src", "repo.list", {"path": "src"}, False),
    ("cat -n 'café file.py'\r\n", "repo.read", {"path": "café file.py"}, True),
    ("head file", "repo.read", {"limit_lines": 10}, False),
    ("head -n 0 file", "repo.read", {"limit_lines": 0}, False),
    ("head -n 5000 file", "repo.read", {"limit_lines": 5000}, False),
    ("tail -n 3 file", "repo.read", {"tail_lines": 3}, False),
    ("grep -n -i -r ' TODO ' src", "repo.search",
     {"query": " TODO ", "path": "src", "regex": False, "case_sensitive": False, "recursive": True}, True),
    ("grep 'a.*b' file", "repo.search", {"query": "a.*b", "regex": False}, False),
    ("find . -name '*.py' -type f", "repo.list",
     {"name_pattern": "*.py", "entry_type": "file", "include_root": True}, False),
    ("find src -type d", "repo.list", {"entry_type": "directory"}, False),
    ("sed -n '2,4p' file", "repo.read", {"start_line": 2, "end_line": 4}, False),
    ("wc -l file", "repo.read", {"count_lines": True}, False),
])
def test_commands_map_to_real_operations(text, operation, subset, numbered):
    action = parse_shell_action(text)
    assert action.operation == operation
    assert subset.items() <= action.arguments.items()
    assert action.line_numbers is numbered
    assert OPERATION_SPECS[action.operation].required_capability in {CAP_REPO_READ, CAP_REPO_SEARCH}
    assert action.arguments["max_tokens"] == SPEC.max_output_tokens


@pytest.mark.parametrize("text", [
    "", " ", "bash -c true", "rm -rf .", "env cat file", "A=x cat file",
    "cat file; rm -rf .", "cat file | wc -l", "ls && cat file", "ls || cat file",
    "cat $(whoami)", "cat `whoami`", "cat $HOME", "cat ${PATH}",
    "cat > file", "cat < file", "cat >> file", "cat 2> file",
    "cat > file <<EOF\nbody\nEOF\n", "cat file\nls", "cat file\rls", "ls\n\r\n",
    "cat ../secret", "cat /etc/passwd", "cat 'a/../../secret'", "cat C:/secret",
    "cat ~root/file", "cat *.py", "cat a\\ b", "cat 'a\\..\\secret'",
    "cat 'unclosed", "cat '\x00file'", "cat '\x1bfile'", "cat '\ud800'",
    "cat file another", "ls -a", "cat -A file", "head -c 12 file",
    "head -n -1 file", "head -n 5001 file", "head -n 9999999999 file",
    "tail -f file", "grep --include='*.py' TODO .", "grep -E TODO .",
    "grep -n -n TODO .", "grep -i", "grep '' .", "grep '" + "x" * 257 + "' .",
    "find . -exec cat file", "find . -type l", "find . -name",
    "sed -i '1,2p' file", "sed '1,2p' file", "sed -n '0,2p' file",
    "sed -n '3,1p' file", "sed -n '1,5001p' file", "sed -n '1p' file",
    "wc file", "wc -c file", "cat '" + "x" * 4097 + "'",
    "cat '" + "é" * 33_000 + "'", "cat " + "a " * 18,
])
def test_rejects_unknown_syntax_injection_and_bounds(text):
    with pytest.raises(ShellFacadeError) as rejected:
        parse_shell_action(text)
    assert len(str(rejected.value).encode("utf-8")) <= 256


def test_unknown_flags_teach_only_the_closed_dialect():
    with pytest.raises(ShellFacadeError, match="unknown flag -X for grep; allowed: -n -i -r"):
        parse_shell_action("grep -X TODO .")


@pytest.mark.parametrize("value", [None, b"ls", 123, {}, [], True])
def test_nontext_is_rejected(value):
    with pytest.raises(ShellFacadeError):
        parse_shell_action(value)


def test_seeded_fuzz_is_total_and_never_spawns():
    generator = random.Random(731_2026)
    alphabet = "ab 012-_'\";|&$()`<>\\/*?[]\n\r\t\x00é\u2028\ud800"
    prefixes = ["", *[command.name + " " for command in SPEC.commands]]
    with patch("subprocess.Popen", side_effect=AssertionError("facade must never spawn")):
        for unused in range(10_000):
            text = generator.choice(prefixes) + "".join(
                generator.choice(alphabet) for unused_character in range(generator.randrange(100))
            )
            try:
                action = parse_shell_action(text)
            except ShellFacadeError:
                continue
            assert action.operation in {"repo.read", "repo.list", "repo.search"}
            assert len(json.dumps(action.arguments).encode()) <= SPEC.max_input_bytes


def test_spec_generates_all_surfaces_without_execution_imports():
    tree = ast.parse(inspect.getsource(shell_facade))
    imports = [node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    imports += [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    assert set(imports) <= {"__future__", "json", "re", "shlex", "dataclasses", "pathlib", "typing", "kitt_protocol"}
    for command in SPEC.commands:
        assert f'"{command.name}"' in shell_grammar()
        assert command.name in shell_contract()
        assert f"`{command.name}`" in shell_reference()
        assert command.operation in OPERATION_SPECS
    assert {command.name for command in SPEC.commands} == {"ls", "cat", "head", "tail", "grep", "find", "sed", "wc"}
    first = parse_shell_action("head file")
    first.arguments["limit_lines"] = 99
    assert parse_shell_action("head file").arguments["limit_lines"] == 10
    document = (Path(__file__).resolve().parents[1] / "docs" / "SHELL_FACADE.md").read_text()
    generated = document.split("<!-- BEGIN GENERATED SHELL DIALECT -->\n", 1)[1]
    assert generated.split("\n<!-- END GENERATED SHELL DIALECT -->", 1)[0] == shell_reference()


@pytest.fixture
def runtime(tmp_path):
    registry = ToolRegistry(root_dir=str(tmp_path))
    try:
        yield SafeRuntime(tmp_path, "ws", "conv", tool_registry=registry)
    finally:
        registry.close()


def execute(runtime, text, **kwargs):
    action = parse_shell_action(text)
    return runtime.execute(
        action.operation, action.arguments,
        effective_capabilities={CAP_REPO_READ, CAP_REPO_SEARCH}, **kwargs,
    )


@pytest.mark.parametrize("command,expected,start,end", [
    ("cat -n data", "one\r\ntwo\u2028still two\nthree", 1, 3),
    ("head -n 1 data", "one\r\n", 1, 1),
    ("tail -n 1 data", "three", 3, 3),
    ("tail -n 2 data", "two\u2028still two\nthree", 2, 3),
    ("tail -n 0 data", "", 4, 3),
    ("head -n 0 data", "", 1, 0),
    ("sed -n '2,2p' data", "two\u2028still two\n", 2, 2),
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
    result = execute(runtime, "wc -l data")
    assert result.success, result.error
    assert result.data == f"{count} data"
    assert result.metadata["newline_count"] == count
    assert result.metadata["full_file_hash"] == hashlib.sha256(content).hexdigest()


def test_reader_budget_and_file_ceiling_remain_enforced(runtime, tmp_path):
    (tmp_path / "data").write_text("é" * 5000)
    result = execute(runtime, "tail -n 1 data")
    assert result.success
    assert len(result.data.encode()) <= SPEC.max_output_tokens * 4
    assert result.metadata["partial_line_truncated"]
    (tmp_path / "huge").write_bytes(b"\n" * (8 * 1024 * 1024 + 1))
    result = execute(runtime, "wc -l huge")
    assert not result.success
    assert "exceeds" in result.error


def test_find_filters_before_result_cap_and_skips_protected_paths(runtime, tmp_path):
    for index in range(501):
        (tmp_path / f"a{index:03}.txt").touch()
    (tmp_path / "z.py").touch()
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "secret.py").touch()
    (tmp_path / ".env.private").touch()
    result = execute(runtime, "find . -name '*.py' -type f")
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
    result = execute(runtime, "find src -name '*.py' -type f")
    assert result.success
    assert result.data["entries"][0]["path"] == "src/inner/yes.py"
    root = execute(runtime, "find src -type d")
    assert root.data["entries"][0]["path"] == "src"
    file_root = execute(runtime, "find src/inner/yes.py -type f")
    assert len(file_root.data["entries"]) == 1


def test_scoped_literal_grep_applies_scope_before_caps(runtime, tmp_path):
    (tmp_path / "outside").write_text("needle\n" * 600)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "file").write_text(" Needle \nneedle\n")
    (tmp_path / "src" / "sub").mkdir()
    (tmp_path / "src" / "sub" / "file").write_text("Needle\n")
    result = execute(runtime, "grep -n -i ' Needle ' src")
    assert result.success, result.error
    assert [(hit["path"], hit["line"]) for hit in result.data["hits"]] == [("src/file", 1)]
    recursive = execute(runtime, "grep -r Needle src")
    assert recursive.success
    assert {hit["path"] for hit in recursive.data["hits"]} == {"src/file", "src/sub/file"}
    literal = execute(runtime, "grep 'N.*e' src")
    assert literal.success and not literal.data["hits"]


def test_search_reports_skipped_binary_and_oversized_files(runtime, tmp_path):
    (tmp_path / "binary").write_bytes(b"\x00needle")
    (tmp_path / "huge").write_bytes(b"n" * (512 * 1024 + 1))
    result = execute(runtime, "grep needle .")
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
        trace_id="shell-facade-test",
    )
    for text in ["ls denied", "cat denied/secret", "grep needle denied", "wc -l .env"]:
        assert not execute(runtime, text, security_context=security).success
    for text in ["find . -type f", "grep -r needle ."]:
        result = execute(runtime, text, security_context=security)
        assert result.success, result.error
        rows = result.data.get("entries", result.data.get("hits"))
        assert rows and all(row["path"].startswith("allowed/") for row in rows)
    for command in SPEC.commands:
        example = {
            "ls": "ls", "cat": "cat allowed/yes", "head": "head allowed/yes",
            "tail": "tail allowed/yes", "grep": "grep needle allowed", "find": "find .",
            "sed": "sed -n '1,1p' allowed/yes", "wc": "wc -l allowed/yes",
        }[command.name]
        action = parse_shell_action(example)
        denied = runtime.execute(action.operation, action.arguments, effective_capabilities=set())
        assert not denied.success
        assert "capability" in denied.error.lower()


def test_symlink_escape_and_missing_files_fail_closed(runtime, tmp_path):
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    try:
        (outside / "secret").write_text("secret\n")
        try:
            (tmp_path / "link").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation unavailable")
        for text in ["cat link/secret", "wc -l link/secret", "grep secret link", "find link", "cat missing"]:
            result = execute(runtime, text)
            assert not result.success, text
    finally:
        (outside / "secret").unlink()
        outside.rmdir()


def test_every_command_reaches_only_read_operations_without_spawning(runtime, tmp_path):
    (tmp_path / "data").write_text("needle\n")
    examples = ["ls", "cat -n data", "head data", "tail data", "grep needle data",
                "find .", "sed -n '1,1p' data", "wc -l data"]
    with patch("subprocess.Popen", side_effect=AssertionError("no model process execution")):
        for text in examples:
            result = execute(runtime, text)
            assert result.success, (text, result.error)
            assert result.operation in {"repo.list", "repo.read", "repo.search"}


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


def test_generated_grammar_supports_find_flags_and_requires_mandatory_flags():
    grammar = shell_grammar()
    from tests.test_constrained_decoding import _Gbnf

    matcher = _Gbnf(grammar)
    for sample in ("find . -name '*.py' -type f", "find src -type d", "sed -n '2,4p' file", "wc -l file"):
        assert matcher.match(sample), sample
    for invalid in ("wc file", "sed '1,2p' file"):
        assert not matcher.match(invalid), invalid
    assert "find PATH [-name VALUE] [-type VALUE]" in shell_contract()
    assert f'{SPEC.final_prefix}"' in shell_contract()
