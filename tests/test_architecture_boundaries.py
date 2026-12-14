"""Guard established dependency and identity boundaries, not directory cosmetics."""

import ast
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from threading import Barrier

from kitt.domain.entities import WorkspaceIdentity
from kitt.history.database import HistoryDatabase
from kitt.history.repository import resolve_workspace_identity


ROOT = Path(__file__).resolve().parents[1]
INFRASTRUCTURE_IMPORTS = {
    "sqlite3", "urllib", "http", "socket", "subprocess",
    "httpx", "prompt_toolkit", "docker", "mcp",
}


def test_domain_imports_only_stdlib_and_domain():
    for path in (ROOT / "kitt/domain").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            for name in names:
                assert name.split(".")[0] not in INFRASTRUCTURE_IMPORTS, (path, node.lineno, name)
                assert (
                    name.split(".")[0] in sys.stdlib_module_names
                    or name.startswith("kitt.domain")
                    or name == "kitt_protocol"
                ), (path, node.lineno, name)


def test_application_depends_only_on_domain_and_protocol_contracts():
    for path in (ROOT / "kitt/application").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            for name in names:
                assert name.split(".")[0] not in INFRASTRUCTURE_IMPORTS, (path, node.lineno, name)
                assert (
                    name.split(".")[0] in sys.stdlib_module_names
                    or name.startswith(("kitt.application", "kitt.domain"))
                    or name == "kitt_protocol"
                ), (path, node.lineno, name)


def test_adapters_do_not_import_interface_composition_or_core():
    for path in (ROOT / "kitt/adapters").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            for name in names:
                assert not name.startswith((
                    "kitt.interface", "kitt.composition", "kitt.core",
                )), (path, node.lineno, name)


def test_result_contract_imports_do_not_load_executors():
    script = """
import sys
import kitt.domain.entities
import kitt.tools.models
import kitt.runtime.models
import kitt.runtime.operations
import kitt.skills.models
assert not {
    "kitt.tools.registry", "kitt.runtime.core_runtime", "kitt.runtime.safe_runtime",
    "kitt.adapters.providers.client", "kitt.interface.tui.app", "prompt_toolkit",
}.intersection(sys.modules)
"""
    subprocess.run([sys.executable, "-I", "-c", script], check=True, timeout=5)


def test_concurrent_workspace_resolution_returns_one_domain_identity(tmp_path):
    db = HistoryDatabase(tmp_path)
    barrier = Barrier(8)

    def resolve(_):
        barrier.wait(timeout=5)
        return resolve_workspace_identity(db, tmp_path / "workspace")

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            identities = list(pool.map(resolve, range(8)))
        assert all(isinstance(identity, WorkspaceIdentity) for identity in identities)
        assert len(set(identities)) == 1
        identity = identities[0]
        assert identity.canonical_root == (tmp_path / "workspace").resolve()
        assert identity["id"] == identity.id
    finally:
        db.close()


def test_internal_runtime_import_graph_has_no_cycles():
    modules = {
        ".".join(path.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__"): path
        for path in (ROOT / "kitt").rglob("*.py")
        if "graphify-out" not in path.parts
    }
    graph = {name: set() for name in modules}

    for name, path in modules.items():
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]

        class Imports(ast.NodeVisitor):
            def add(self, imported):
                if imported in modules and imported != name:
                    graph[name].add(imported)

            def visit_If(self, node):
                check = node.test
                type_only = (isinstance(check, ast.Name) and check.id == "TYPE_CHECKING") or (
                    isinstance(check, ast.Attribute) and check.attr == "TYPE_CHECKING"
                )
                if type_only:
                    for child in node.orelse:
                        self.visit(child)
                else:
                    self.generic_visit(node)

            def visit_Import(self, node):
                for item in node.names:
                    self.add(item.name)

            def visit_ImportFrom(self, node):
                base = node.module or ""
                if node.level:
                    parts = package.split(".")
                    prefix = ".".join(parts[: len(parts) - node.level + 1])
                    base = prefix + ("." + base if base else "")
                for item in node.names:
                    candidate = base + "." + item.name
                    self.add(candidate if candidate in modules else base)

        Imports().visit(ast.parse(path.read_text()))

    done, active = set(), []

    def visit(name):
        assert name not in active, "Circular dependency: " + " -> ".join([*active, name])
        if name in done:
            return
        active.append(name)
        for dependency in sorted(graph[name]):
            visit(dependency)
        active.pop()
        done.add(name)

    for name in graph:
        visit(name)


def test_composition_shares_one_context_engine_and_repository_index(tmp_path):
    from kitt.composition.runtime import KittRuntime
    from kitt.core.runtime_config import RuntimeConfig

    runtime = KittRuntime.build(
        str(tmp_path), RuntimeConfig(history_enabled=False, persistence_enabled=False)
    )
    try:
        assert runtime.context_engine is runtime.processor.context_engine
        assert runtime.context_engine is runtime.registry.context_engine
        assert runtime.context_engine.index is runtime.repository_index
        assert runtime.processor.repository_index is runtime.repository_index
    finally:
        runtime.close()


def test_workspace_metadata_cannot_redirect_canonical_root(tmp_path):
    db = HistoryDatabase(tmp_path)
    try:
        original = resolve_workspace_identity(db, tmp_path)
        with db.get_connection() as connection:
            connection.execute(
                "UPDATE workspaces SET git_root=? WHERE id=?",
                (str(tmp_path.parent), original.id),
            )
        resolved = resolve_workspace_identity(db, tmp_path)
        assert resolved.id == original.id
        assert resolved.canonical_root == tmp_path.resolve()
    finally:
        db.close()


def test_turn_constructor_receives_services_without_assembling_them():
    path = ROOT / "kitt/core/turn_processor.py"
    tree = ast.parse(path.read_text())
    coordinator = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TurnProcessor")
    constructor = next(n for n in coordinator.body if isinstance(n, ast.FunctionDef) and n.name == "__init__")
    assembled_services = {
        "TaskRouter", "RoutingPolicy", "MemoryManager", "SkillManager", "ContextEngine",
        "ConversationWorkingSetStore", "ContextResolver", "SkillDiscovery", "ToolRegistry",
        "PatchParser", "EditStrategySelector", "EditStrategyTracker", "BuildDetector", "LLMClient",
    }
    assert not {
        n.func.id for n in ast.walk(constructor)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }.intersection(assembled_services)


def test_standalone_turn_shares_an_in_memory_index_when_persistence_disabled(tmp_path):
    from kitt.composition.turn import build_turn_processor
    from kitt.core.runtime_config import RuntimeConfig

    with build_turn_processor(str(tmp_path), config=RuntimeConfig(persistence_enabled=False)) as processor:
        assert processor.context_engine is processor.registry.context_engine
        assert processor.context_engine.index is processor.registry.repository_index
        assert processor.context_engine.index.in_memory
        assert not (tmp_path / ".kitt/index/index.db").exists()


def test_conflicting_injected_engines_fail_before_constructing_services(monkeypatch, tmp_path):
    from types import SimpleNamespace
    import pytest
    from kitt.composition import turn

    def unexpected_router(**_kwargs):
        raise AssertionError("must reject conflicting engines before allocating services")

    monkeypatch.setattr(turn, "TaskRouter", unexpected_router)
    with pytest.raises(ValueError, match="share one ContextEngine"):
        turn.build_turn_processor(str(tmp_path), context_engine=object(),
            registry=SimpleNamespace(context_engine=object()))


def test_failed_turn_assembly_closes_only_its_owned_index(monkeypatch, tmp_path):
    import pytest
    from kitt.composition import turn
    from kitt.core.runtime_config import RuntimeConfig

    indexes = []
    real_index = turn.RepositoryIndex

    def record_index(*args, **kwargs):
        index = real_index(*args, **kwargs)
        indexes.append(index)
        return index

    def broken_registry(**_kwargs):
        raise RuntimeError("registry construction failed")

    monkeypatch.setattr(turn, "RepositoryIndex", record_index)
    monkeypatch.setattr(turn, "ToolRegistry", broken_registry)
    with pytest.raises(RuntimeError, match="registry construction failed"):
        turn.build_turn_processor(str(tmp_path), config=RuntimeConfig(persistence_enabled=False))
    assert len(indexes) == 1 and indexes[0]._closed

    borrowed = real_index(tmp_path, in_memory=True)
    from kitt.context_engine.engine import ContextEngine
    try:
        with pytest.raises(RuntimeError, match="registry construction failed"):
            turn.build_turn_processor(str(tmp_path), context_engine=ContextEngine(borrowed))
        assert not borrowed._closed
    finally:
        borrowed.close()


def test_successful_turn_shutdown_preserves_borrowed_engine(tmp_path):
    from kitt.composition.turn import build_turn_processor
    from kitt.context_engine.engine import ContextEngine
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.index.repository import RepositoryIndex

    index = RepositoryIndex(tmp_path, in_memory=True)
    engine = ContextEngine(index)
    try:
        processor = build_turn_processor(str(tmp_path), context_engine=engine,
                                        config=RuntimeConfig(persistence_enabled=False))
        processor.close()
        processor.close()
        processor.registry.close()
        assert engine.index is index and not index._closed
    finally:
        engine.close()


def test_standalone_turn_shutdown_disposes_owned_registry_and_engine(tmp_path):
    from unittest.mock import Mock
    from kitt.composition.turn import build_turn_processor
    from kitt.core.runtime_config import RuntimeConfig

    processor = build_turn_processor(str(tmp_path), config=RuntimeConfig(persistence_enabled=False))
    index = processor.context_engine.index
    manager = Mock()
    processor.registry.process_manager = manager
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(lambda _: processor.close(), range(8)))
    assert index._closed and processor.context_engine.index is None
    manager.close.assert_called_once()
