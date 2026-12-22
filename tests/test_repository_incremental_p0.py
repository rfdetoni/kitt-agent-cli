"""Correctness and bounded-work regressions for repository reconciliation."""
from concurrent.futures import ThreadPoolExecutor
import os
import sqlite3
from threading import Event

from kitt.context_engine.engine import ContextEngine
from kitt.index.graph import RepositoryGraph
from kitt.index.repository import RepositoryIndex
from kitt.index.scanner import RepositoryScanner
from kitt.index.schema import INDEX_SCHEMA_SQL
from kitt.security.workspace_fs import WorkspaceFileSystem
from kitt.validation.process_diagnostics import source_diagnostics


def test_warm_scan_reuses_safe_stats_and_probes_only_changed_file(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text("def a():\n    return 1\n")
    (tmp_path / "pyproject.toml").write_text('[project]\nname="fixture"\n')
    counts = {"git": 0, "prefix": 0, "read": 0}
    original_prefix = WorkspaceFileSystem.read_prefix
    original_read = WorkspaceFileSystem.read

    def inventory(self):
        counts["git"] += 1
        return ["a.py", "a.py", "pyproject.toml"]

    def read_prefix(self, *a, **kw):
        counts["prefix"] += 1
        return original_prefix(self, *a, **kw)

    def read(self, *a, **kw):
        counts["read"] += 1
        return original_read(self, *a, **kw)

    monkeypatch.setattr(RepositoryScanner, "_git_files", inventory)
    monkeypatch.setattr(WorkspaceFileSystem, "read_prefix", read_prefix)
    monkeypatch.setattr(WorkspaceFileSystem, "read", read)
    with RepositoryIndex(tmp_path) as index:
        assert index.build_or_update()["updated"] == 2
        counts.update(git=0, prefix=0, read=0)
        assert index.build_or_update()["updated"] == 0
        # The optional .kittignore lookup may call read, but manifests/source do not.
        assert counts == {"git": 1, "prefix": 0, "read": 1}
        p.write_text("def a():\n    return 5\n")
        counts.update(git=0, prefix=0, read=0)
        assert index.build_or_update()["updated"] == 1
        assert counts == {"git": 1, "prefix": 1, "read": 2}


def test_same_size_and_restored_mtime_invalidates_persisted_stamp(tmp_path):
    path = tmp_path / "a.py"
    path.write_text("def old_name():\n    return 1\n")
    orig = path.stat()
    with RepositoryIndex(tmp_path) as first:
        assert first.build_or_update()["updated"] == 1
    path.write_text("def new_name():\n    return 1\n")
    os.utime(path, ns=(orig.st_atime_ns, orig.st_mtime_ns))
    # On Windows ctime is creation time rather than metadata change time.
    # Explicit known mutations always verify the actual digest there as well.
    with RepositoryIndex(tmp_path) as current:
        if os.name == "nt":
            stats = current.update_paths(["a.py"], verify_paths=["a.py"])
        else:
            stats = current.build_or_update()
        assert stats["updated"] == 1
        assert current.symbol_signatures("new_name", exact=True)
        assert not current.symbol_signatures("old_name", exact=True)


def test_content_equal_touch_is_not_a_reparse(tmp_path, monkeypatch):
    path = tmp_path / "s.py"
    path.write_text("def value():\n    return 1\n")
    with RepositoryIndex(tmp_path) as index:
        index.update_paths(["s.py"])
        generation = index.index_generation()
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

        def forbidden_parser(*a, **kw):
            raise AssertionError("metadata-only edits must not reparse")

        monkeypatch.setattr(index.parser_registry, "parse", forbidden_parser)
        assert index.update_paths(["s.py"], verify_paths=["s.py"])["updated"] == 0
        assert index.index_generation() == generation


def test_existing_schema_migrates_as_unverified_then_reuses(tmp_path):
    dbdir = tmp_path / ".kitt" / "index"
    dbdir.mkdir(parents=True)
    with sqlite3.connect(dbdir / "index.db") as legacy:
        legacy.executescript(INDEX_SCHEMA_SQL.replace("    change_stamp TEXT NOT NULL DEFAULT '',\n", ""))
    (tmp_path / "x.py").write_text("def migrated():\n    return 1\n")
    with RepositoryIndex(tmp_path) as item:
        assert item.metadata()["schema_version"] == "4"
        assert item.build_or_update()["updated"] == 1
        assert item.build_or_update()["updated"] == 0


def test_body_only_does_not_rebuild_edges_and_rename_refreshes_callers(tmp_path, monkeypatch):
    (tmp_path / "entry.py").write_text("def entry():\n    return endpoint()\n")
    target = tmp_path / "service.py"
    target.write_text("def endpoint():\n    return 1\n")
    (tmp_path / "independent.py").write_text("def unrelated():\n    return entry()\n")
    with RepositoryIndex(tmp_path) as index:
        index.build_or_update()
        assert index.graph.adj["entry.py"] == [("service.py", 1.)]
        assert index.graph.adj["independent.py"] == [("entry.py", 1.)]
        original = index._refresh_reference_edges_for_sources_locked
        rebuilds = []

        def spy(ids, paths):
            rebuilds.append(len(ids))
            return original(ids, paths)

        def forbidden_full():
            raise AssertionError("known edit must not rebuild entire graph")

        monkeypatch.setattr(index, "_rebuild_reference_edges_locked", forbidden_full)
        monkeypatch.setattr(index, "_refresh_reference_edges_for_sources_locked", spy)
        target.write_text("def endpoint():\n    return 25\n")
        assert index.build_or_update()["updated"] == 1
        assert rebuilds == []
        target.write_text("def other_symbol():\n    return 25\n")
        assert index.build_or_update()["updated"] == 1
        assert rebuilds == [1]
        assert "entry.py" not in index.graph.adj
        assert index.graph.adj["independent.py"] == [("entry.py", 1.)]
        assert not index.symbol_graph("entry", direction="downstream")


def test_targeted_parsing_keeps_queries_live_and_does_not_overwrite_newer_data(tmp_path, monkeypatch):
    path = tmp_path / "x.py"
    path.write_text("def original():\n    return 1\n")
    with RepositoryIndex(tmp_path) as index:
        index.update_paths(["x.py"])
        original = index.parser_registry.parse
        parsing, release = Event(), Event()

        def parse(*args, **kwargs):
            if "older_version" in kwargs["content"]:
                parsing.set()
                assert release.wait(5)
            return original(*args, **kwargs)

        monkeypatch.setattr(index.parser_registry, "parse", parse)
        path.write_text("def older_version():\n    return 1\n")
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(index.update_paths, ["x.py"])
            try:
                assert parsing.wait(3)
                path.write_text("def newer_version():\n    return 5\n")
                new = pool.submit(index.update_paths, ["x.py"])
                assert new.result(timeout=2)["updated"] == 1
                assert index.symbol_signatures("newer_version", exact=True)
            finally:
                release.set()
            assert first.result(timeout=3)["updated"] == 0
        assert not index.symbol_signatures("older_version", exact=True)
        assert index.symbol_signatures("newer_version", exact=True)


def test_file_budget_is_partial_and_preserves_omitted_previously_indexed_files(tmp_path):
    (tmp_path / "a.txt").write_text("a" * 20)
    (tmp_path / "b.txt").write_text("b" * 20)
    with RepositoryIndex(tmp_path, max_total_bytes=30) as index:
        index.update_paths(["b.txt"])
        # A targeted update is bounded too; known adjacency remains visible.
        (tmp_path / "b.txt").write_text("c" * 20)
        targeted = index.update_paths(["a.txt", "b.txt"])
        assert targeted["state"] == "PARTIAL" and targeted["updated"] == 1
        r = index.build_or_update()
        assert r["state"] == "PARTIAL" and r["deleted"] == 0
        assert index.ready_stats()["indexed_files"] == 2


def test_graph_reverse_removal_preserves_indexes_for_high_fan_in():
    graph = RepositoryGraph()
    for i in range(300):
        graph.add_edge(f"src-{i}", "target")
    for i in range(0, 300, 2):
        graph.remove_outgoing(f"src-{i}")
    for i in range(1, 300, 2):
        graph.add_edge(f"src-{i}", "target", 2)
    assert len(graph.rev_adj["target"]) == 150
    assert dict(graph.rev_adj["target"]) == {f"src-{i}": 2. for i in range(1, 300, 2)}


def test_dirty_paths_preserve_dotfiles_and_reject_parent_traversal():
    with ContextEngine(persistence_enabled=False) as context:
        context.mark_dirty(["./.tool.py", "../outside.py", r"src\sub.py", "/absolute.py"])
        paths, workspace = context._take_dirty_paths()
        assert not workspace
        assert paths == [".tool.py", "src/sub.py"]


def test_compact_diagnostics_keep_rust_and_python_multiline_and_local_paths(tmp_path):
    log = '''error[E0308]: mismatched types
 --> src/lib.rs:4:7
  |
Traceback (most recent call last):
  File "/outside/service.py", line 1, in run
  File "src/task.py", line 23, in main
ValueError: unexpected value
error[E0425]: unknown name
 --> C:\\outside\\a.rs:30:1
'''
    rows = source_diagnostics(log, "", tmp_path)
    assert [(row["file"], row["line"], row["col"], row["code"]) for row in rows] == [
        ("src/lib.rs", 4, 7, "E0308"), ("src/task.py", 23, None, "ValueError"),
    ]
    assert not source_diagnostics(log, "", tmp_path, limit=0)


def test_targeted_files_changed_during_parse_are_requeued_before_next_context(tmp_path, monkeypatch):
    path = tmp_path / "a.py"
    path.write_text("def original():\n    return 1\n")
    with RepositoryIndex(tmp_path) as index, ContextEngine(index, refresh_interval_seconds=3600) as context:
        assert index.build_or_update()["state"] == "READY"
        scheduled = []
        monkeypatch.setattr(index, "schedule_background_update", lambda: scheduled.append(True))
        original = index.parser_registry.parse

        def racing_parse(*args, **kwargs):
            if "intermediate" in kwargs["content"]:
                path.write_text("def stable_latest():\n    return 5\n")
            return original(*args, **kwargs)

        monkeypatch.setattr(index.parser_registry, "parse", racing_parse)
        path.write_text("def intermediate():\n    return 2\n")
        context.mark_dirty(["a.py"])
        first = context._refresh_index([])
        assert first["state"] == "PARTIAL"
        assert first["retry_paths"] == ["a.py"]
        assert first["deleted"] == 0
        assert not index.symbol_signatures("intermediate", exact=True)
        assert scheduled
        second = context._refresh_index([])
        assert second["updated"] == 1
        assert "retry_paths" not in second
        assert index.symbol_signatures("stable_latest", exact=True)
        assert not index.symbol_signatures("original", exact=True)


def test_targeted_transient_read_does_not_delete_but_stable_binary_does(tmp_path, monkeypatch):
    path = tmp_path / "a.py"
    path.write_text("def original():\n    return 1\n")
    with RepositoryIndex(tmp_path) as index:
        index.build_or_update()
        original_read = index.workspace_fs.read

        def failed_read(*args, **kwargs):
            raise PermissionError("transient filesystem error")

        monkeypatch.setattr(index.workspace_fs, "read", failed_read)
        partial = index.update_paths(["a.py"], verify_paths=["a.py"])
        assert partial["state"] == "PARTIAL" and partial["retry_paths"] == ["a.py"]
        assert partial["deleted"] == 0 and index.symbol_signatures("original", exact=True)
        monkeypatch.setattr(index.workspace_fs, "read", original_read)
        path.write_bytes(b"no\0longer\0text")
        removed = index.update_paths(["a.py"])
        assert removed["deleted"] == 1 and "retry_paths" not in removed
        assert not index.symbol_signatures("original", exact=True)


def test_rebuild_recovers_graph_after_failed_background_commit_series(tmp_path, monkeypatch):
    source = tmp_path / "a_service.py"
    trigger = tmp_path / "z_trigger.py"
    source.write_text("def endpoint():\n    return 1\n")
    trigger.write_text("def seed():\n    return 1\n")
    (tmp_path / "b_caller.py").write_text("def entry():\n    return endpoint()\n")
    with RepositoryIndex(tmp_path) as index:
        index.build_or_update()
        assert index.graph.adj["b_caller.py"] == [("a_service.py", 1.)]
        original = index.parser_registry.parse

        def break_later(path, *args, **kwargs):
            if path.name == trigger.name:
                raise RuntimeError("interrupted after first batch")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(index, "_file_batch_size", lambda: 1)
        monkeypatch.setattr(index.parser_registry, "parse", break_later)
        source.write_text("def renamed_endpoint():\n    return 5\n")
        trigger.write_text("def renamed_trigger():\n    return 2\n")
        index._background_build()
        # Files committed, final graph rebuild did not; recovery must not
        # mistake the already-updated file stamp for an updated graph.
        assert index.metadata()["state"] == "DEGRADED"
        assert index.symbol_signatures("renamed_endpoint", exact=True)
        assert index.graph.adj["b_caller.py"] == [("a_service.py", 1.)]
        monkeypatch.setattr(index.parser_registry, "parse", original)
        assert index.build_or_update()["state"] == "READY"
        assert "b_caller.py" not in index.graph.adj
        assert index._conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0] == 0
