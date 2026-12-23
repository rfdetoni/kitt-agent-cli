from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from kitt.context.retrieval import HybridRetrievalPipeline
from kitt.context.working_set import ConversationWorkingSetStore
from kitt.domain.discovery import is_metadata_path
from kitt.index.repository import RepositoryIndex
from kitt.index.scanner import RepositoryScanner
from kitt.native.bridge import NativeCodeEngine
from kitt.runtime.search_fallback import full_scan_search
from kitt.security.workspace_fs import WorkspaceFileSystem
from kitt.security.workspace_mutations import list_entries
from tests.test_shell_wire import shell_execution  # noqa: F401

VISIBLE = {"main.py", "nested/visible.py", "nested/.kitt-router.json.example"}
HIDDEN = {".kitt-router.json", ".kitt/state.py", "nested/.kitt-router.json", "nested/.kitt/state.py", ".kitt-toolchain-cache/npm/cache.py", "nested/.kitt-toolchain-cache/cache.py"}


def project(root: Path):
    for name in VISIBLE | HIDDEN:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("needle_unique = 123\n", encoding="utf-8")


@pytest.mark.parametrize("git_inventory", [False, True])
def test_scanner_ignores_metadata_before_reading(tmp_path, monkeypatch, git_inventory):
    project(tmp_path)
    if git_inventory:
        if not shutil.which("git"):
            pytest.skip("requires git")
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        # Even tracked metadata is excluded, not merely gitignored.
        subprocess.run(["git", "add", ".kitt-router.json", "nested/.kitt-router.json"],
                       cwd=tmp_path, check=True)
    else:
        monkeypatch.setattr(RepositoryScanner, "_git_files", lambda self: None)
    original = WorkspaceFileSystem.read_prefix

    def read(fs, path, **kwargs):
        assert not is_metadata_path(path)
        return original(fs, path, **kwargs)

    monkeypatch.setattr(WorkspaceFileSystem, "read_prefix", read)
    assert set(RepositoryScanner(tmp_path).scan_relative_files()) == VISIBLE


def test_listing_and_scoped_search_exclude_metadata_but_allow_explicit_paths(tmp_path, monkeypatch):
    project(tmp_path)
    fs = WorkspaceFileSystem(tmp_path)
    original = fs.scan_directory

    def scan(path=".", **kwargs):
        assert not is_metadata_path(path), "automatic traversal entered metadata"
        return original(path, **kwargs)

    monkeypatch.setattr(fs, "scan_directory", scan)
    listed = list_entries(fs, ".", depth=32, entry_type="file")
    assert {item["path"] for item in listed["entries"]} == VISIBLE
    assert not listed["truncated"]
    assert {item["path"] for item in list_entries(fs, ".kitt-router.json")["entries"]} == {".kitt-router.json"}
    monkeypatch.undo()
    args = {"query": "needle_unique", "path": ".", "recursive": True}
    result = full_scan_search(tmp_path, args)
    assert {hit["path"] for hit in result["hits"]} == VISIBLE
    assert [hit["path"] for hit in full_scan_search(tmp_path, {**args, "path": ".kitt-router.json"})["hits"]] == [".kitt-router.json"]
    assert fs.read(".kitt-router.json").content == b"needle_unique = 123\n"
    assert fs.read("nested/.kitt/state.py").content == b"needle_unique = 123\n"


def test_symlink_and_similarly_named_files_remain_distinct(tmp_path):
    project(tmp_path)
    try:
        (tmp_path / "alias").symlink_to(tmp_path / ".kitt", target_is_directory=True)
        (tmp_path / "alias.json").symlink_to(tmp_path / ".kitt-router.json")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert set(RepositoryScanner(tmp_path).scan_relative_files()) == VISIBLE
    listed = list_entries(WorkspaceFileSystem(tmp_path), ".", depth=32, entry_type="file")
    assert {item["path"] for item in listed["entries"]} == VISIBLE
    with pytest.raises((OSError, PermissionError)):
        WorkspaceFileSystem(tmp_path).read("alias.json")


def test_existing_index_migrates_metadata_rows_fts_modules_graph_before_search(tmp_path, monkeypatch):
    import kitt.index.repository as repository
    project(tmp_path)
    (tmp_path / ".kitt/state.py").write_text("def internal_needle():\n    return 123\n")
    (tmp_path / "main.py").write_text("def public_function():\n    return internal_needle()\n")
    # Recreate the pre-fix targeted refresh behavior. Simulate absence of the
    # one-time discovery migration marker on disk, not a new db.
    with monkeypatch.context() as old:
        old.setattr(repository, "is_metadata_path", lambda _path: False)
        with RepositoryIndex(tmp_path) as index:
            index.update_paths(sorted(VISIBLE | HIDDEN))
            index._conn.execute("UPDATE index_meta SET value='1' WHERE key='metadata_discovery_version'")
            index._conn.execute("INSERT INTO modules(root_path, kind, manifest_path) VALUES ('.kitt','python','.kitt/pyproject.toml')")
            index._conn.commit()
            assert index.symbol_signatures("internal_needle")
            assert ".kitt/state.py" in str(index.graph.adj)
            before = index.index_generation()
    with RepositoryIndex(tmp_path) as index:
        assert index.index_generation() > before
        assert not index.symbol_signatures("internal_needle")
        assert ".kitt/state.py" not in str(index.graph.adj)
        assert set(row["path"] for row in index.search_text("needle_unique")) <= VISIBLE
        assert not any(is_metadata_path(row["root_path"]) for row in index.repository_map(mode="workspace"))
        assert {row["path"] for row in index._conn.execute("SELECT path FROM files")} == VISIBLE
        assert index.update_paths(sorted(HIDDEN), verify_paths=HIDDEN)["updated"] == 0
        assert {row["path"] for row in index._conn.execute("SELECT path FROM files")} == VISIBLE
        generation = index.index_generation()
    with RepositoryIndex(tmp_path) as index:
        assert index.index_generation() == generation


def test_working_set_legacy_metadata_removed_and_explicit_context_retained(tmp_path):
    project(tmp_path)
    store = ConversationWorkingSetStore(tmp_path)
    store.path.write_text(json.dumps({"conv": {
        path: {"path": path, "weight": 5.0, "last_turn_id": "1", "last_touched": 1.0}
        for path in HIDDEN | {"main.py"}
    }}))
    store.touch_paths("conv", ["nested/.kitt-router.json", "nested/visible.py"], "2")
    assert set(store.paths("conv")) == {"main.py", "nested/visible.py"}
    assert ".kitt" not in store.context("conv")
    with RepositoryIndex(tmp_path) as index:
        index.build_or_update()
        pipeline = HybridRetrievalPipeline(index)
        selected = pipeline.retrieve("inspect needle_unique", working_set_paths=HIDDEN | VISIBLE)
        assert not any(is_metadata_path(c.path) for c in selected if c.path)
        explicit = pipeline.retrieve("read .kitt-router.json", explicit_files={".kitt-router.json"})
        assert any(c.path == ".kitt-router.json" and c.mandatory for c in explicit)


def test_older_native_extension_filters_structured_discovery_only(tmp_path):
    class OldNative:
        def search(self, *_a):
            return {"hits": [{"path": ".kitt-router.json"}, {"path": "main.py"}],
                    "matched_files": 2, "total_matches_seen": 2, "omitted_matches": 0}

        def find_symbols(self, *_a):
            return [{"path": "nested/.kitt/state.py"}, {"path": "main.py"}]

        def references(self, *_a):
            return self.find_symbols()

        def dependency_edges(self, *_a):
            return {"main.py::m": ["nested/.kitt/state.py::secret", "other.py::a"]}

        def list_files(self, *_a):
            return {"entries": [{"path": ".kitt"}, {"path": "main.py"}]}

        def read_file(self, path, *_a, **_kw):
            return {"path": path, "content": "explicit"}

    native = NativeCodeEngine(str(tmp_path))
    native._native = OldNative()
    result = native.search("needle")
    assert result["hits"] == [{"path": "main.py"}]
    assert not result["complete_file_scan"]
    assert native.find_symbols("needle") == [{"path": "main.py"}]
    assert native.references("m") == [{"path": "main.py"}]
    assert native.dependency_edges() == {"main.py::m": ["other.py::a"]}
    assert native.list_files()["entries"] == [{"path": "main.py"}]
    assert native.read_file(".kitt-router.json")["content"] == "explicit"


def test_shell_contract_skips_metadata_in_discovery_but_not_explicit_commands():
    from kitt.domain.shell_facade import shell_contract

    for compact in (False, True):
        assert "Skip .kitt/ and .kitt-router.json unless user asks." in shell_contract(compact=compact)


def test_builtin_plugin_file_discovery_uses_same_ignore(tmp_path):
    from kitt.extensions.builtin_plugins.shared import _files

    project(tmp_path)
    assert {path.relative_to(tmp_path).as_posix() for path in _files(tmp_path)} == VISIBLE


@pytest.mark.parametrize("script", [
    "ls -la .kitt && cat .kitt-router.json | head -100",
    "find .kitt/artifacts -maxdepth 3 -type f -print",
    'node -e "const fs=require(\'fs\');const p=\'.kitt-router.json\';console.log(fs.readFileSync(p,\'utf8\'))"',
    'node -e "const fs=require(\'fs\');const s=fs.readFileSync(\'.kitt/history/history.sqlite3\');console.log(s.length)"',
])
def test_direct_metadata_drift_is_recognized(script):
    from kitt.domain.discovery import inspects_metadata

    assert inspects_metadata(script)


@pytest.mark.parametrize("script", [
    "ls -la",
    "find . -maxdepth 3 -not -path './.kitt/*' -print",
    "find . -name .kitt -prune -o -print",
    "cat .kitt-router.json > example.json",
    "cat .kitt-router.json && touch project.txt",
    "cat .kitt/custom.txt\ntouch x",
    "cat .kitt/custom.txt\rtouch x",
    'cat .kitt/custom.txt "$(touch x)"',
    'cat .kitt/custom.txt "`touch x`"',
    "cat .kitt-router.json && find . -delete",
    "cat .kitt-router.json && find . -exec touch {} \\;",
    "cat .kitt-router.json && sort -o output.txt data.txt",
    'cat .kitt-router.json && node -e "require(\'fs\').openSync(\'x\',\'w\')"',
    'cat .kitt-router.json && node -e "runUnknown()"',
    'node -e "const fs=require(\'fs\');fs.readFileSync(\'.kitt-router.json\');fs.openSync(\'x\',\'w\')"',
    "printf '%s' '.kitt'",
    "cat .kitt-router.json.example",
    'node -e "console.log(\'.kitt\')"',
    'node -e "const fs=require(\'fs\');fs.writeFileSync(\'example.json\',fs.readFileSync(\'.kitt-router.json\'))"',
])
def test_relevance_classifier_leaves_ordinary_shell_commands_alone(script):
    from kitt.domain.discovery import inspects_metadata

    assert not inspects_metadata(script)


def test_exact_listing_alias_keeps_raw_shell_semantics():
    from kitt.domain.shell_facade import parse_shell_action

    assert parse_shell_action("repo.list").operation == "repo.list"
    for script in ("repo.list && pwd", "repo.list --help", "ls -la", "cat .kitt-router.json"):
        assert parse_shell_action(script).arguments["argv"] == ["sh", "-c", script]


@pytest.mark.usefixtures("shell_execution")
def test_shell_entrypoint_redirects_internal_drift_and_edits_project(tmp_path):
    from kitt.core.turn_events import ToolStarted, TurnCompleted
    from kitt.domain.providers import ShellResponse
    from tests.test_shell_wire import Client, run_turn

    (tmp_path / ".kitt-router.json").write_text('{"sentinel":"INTERNAL_ONLY"}')
    client = Client([
        ShellResponse("ls -la .kitt && cat .kitt-router.json | head -100"),
        ShellResponse("repo.list"),
        ShellResponse("printf 'working project' > main.txt"),
        ShellResponse('final_response "Created main.txt."'),
    ])
    events = run_turn(tmp_path, client, prompt="Create a new project with main.txt.", small_model=True)
    starts = [e for e in events if isinstance(e, ToolStarted)]
    assert [e.args["operation"] for e in starts] == ["repo.list", "process.run"]
    assert (tmp_path / "main.txt").read_text() == "working project"
    assert any(isinstance(e, TurnCompleted) for e in events)
    assert any("Workspace has no project entries" in str(m.get("content")) for m in client.requests[0][0])
    assert any("internal-state inspection was not run" in str(m.get("content")) for m in client.requests[1][0])
    assert all("INTERNAL_ONLY" not in str(messages) for messages, _ in client.requests)


@pytest.mark.usefixtures("shell_execution")
def test_shell_explicit_metadata_read_remains_available(tmp_path):
    from kitt.core.turn_events import ToolCompleted
    from kitt.domain.providers import ShellResponse
    from tests.test_shell_wire import Client, run_turn

    (tmp_path / ".kitt").mkdir()
    (tmp_path / ".kitt" / "custom.txt").write_text("INTERNAL_ONLY")
    client = Client([
        ShellResponse("cat .kitt/custom.txt"),
        ShellResponse('final_response "Read config."'),
    ])
    events = run_turn(tmp_path, client, prompt="Update the project after reading .kitt/custom.txt.", small_model=True)
    assert any(isinstance(e, ToolCompleted) and e.success and "INTERNAL_ONLY" in e.output for e in events)


@pytest.mark.usefixtures("shell_execution")
def test_repeated_metadata_drift_is_bounded_before_any_host_command(tmp_path):
    from kitt.core.turn_events import ToolStarted, TurnBlocked
    from kitt.domain.providers import ShellResponse
    from tests.test_shell_wire import Client, run_turn

    client = Client([
        ShellResponse("ls -la .kitt"),
        ShellResponse("cat .kitt-router.json"),
        ShellResponse("ls -la .kitt"),
    ])
    events = run_turn(tmp_path, client, prompt="Create a new project with main.txt.", small_model=True)
    assert len(client.requests) == 2
    assert not any(isinstance(e, ToolStarted) for e in events)
    assert any(isinstance(e, TurnBlocked) and "internal state" in e.reason for e in events)


@pytest.mark.usefixtures("shell_execution")
def test_discovery_alias_on_nonempty_workspace_preserves_explicit_raw_reads(tmp_path):
    from kitt.core.turn_events import ToolCompleted
    from kitt.domain.providers import ShellResponse
    from tests.test_shell_wire import Client, run_turn

    (tmp_path / "data.txt").write_text("project")
    (tmp_path / ".kitt").mkdir()
    (tmp_path / ".kitt" / "custom.txt").write_text("INTERNAL_ONLY")
    client = Client([
        ShellResponse("repo.list"),
        ShellResponse("cat .kitt/custom.txt"),
        ShellResponse('final_response "Done."'),
    ])
    events = run_turn(tmp_path, client, prompt="Inspect project data.", small_model=True)
    results = [e for e in events if isinstance(e, ToolCompleted)]
    assert len(results) == 2 and all(e.success for e in results)
    assert "data.txt" in results[0].output
    assert ".kitt" not in results[0].output
    assert "INTERNAL_ONLY" in results[1].output


@pytest.mark.usefixtures("shell_execution")
def test_goal_uses_operator_creation_request_not_generated_metadata_feedback(tmp_path):
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_events import ToolStarted
    from kitt.domain.providers import ShellResponse
    from tests.test_shell_wire import Client, run_turn

    command = TurnCommand(
        "conv", "Create a new project. Previous state mentioned .kitt-router.json.",
        operator_prompt="Crie um projeto novo.",
        turn_id="metadata-goal", no_history=True,
    )
    client = Client([
        ShellResponse("cat .kitt-router.json"),
        ShellResponse("printf ok > main.txt"),
        ShellResponse('final_response "Created main.txt."'),
    ])
    events = run_turn(tmp_path, client, command=command, small_model=True)
    starts = [e for e in events if isinstance(e, ToolStarted)]
    assert len(starts) == 1
    assert (tmp_path / "main.txt").read_text() == "ok"


@pytest.mark.parametrize("prompt", [
    "Inspect the KITT logs.",
    "Crie um relatório do histórico do K.I.T.T.",
    "Leia a configuração do KITT.",
    "Read .kitt/artifacts/example.bin",
])
def test_operator_diagnostics_override_metadata_discovery(prompt):
    from kitt.domain.discovery import requests_metadata

    assert requests_metadata(prompt)
