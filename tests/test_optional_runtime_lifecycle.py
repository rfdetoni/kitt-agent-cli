from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from kitt.composition import runtime as composition
from kitt.core.runtime_config import RuntimeConfig


@pytest.fixture
def runtime(tmp_path):
    runtime = composition.KittRuntime.build(
        str(tmp_path), RuntimeConfig(history_enabled=False, persistence_enabled=False)
    )
    try:
        yield runtime
    finally:
        runtime.close()


def test_runtime_import_and_build_do_not_load_dreaming():
    script = """
import sys, tempfile
from kitt.composition.runtime import KittRuntime
from kitt.core.runtime_config import RuntimeConfig
with tempfile.TemporaryDirectory() as root:
    runtime = KittRuntime.build(root, RuntimeConfig(history_enabled=False, persistence_enabled=False))
    try:
        assert runtime.dream_service is None
        assert runtime.dream_scheduler is None
        assert runtime.extensions is None
        assert runtime.agent_registry is None
        assert not any(name.startswith('kitt.dreaming') for name in sys.modules)
        assert not any(name.startswith('kitt.extensions') for name in sys.modules)
    finally:
        runtime.close()
"""
    subprocess.run(
        [sys.executable, "-c", script], check=True, timeout=15,
        cwd=Path(__file__).resolve().parents[1], capture_output=True,
    )


def test_dreaming_concurrent_initialization_owns_one_client(runtime, monkeypatch):
    client = SimpleNamespace(profile=SimpleNamespace(backend="ollama", model="test"), close=Mock())
    factory = Mock(return_value=client)
    monkeypatch.setattr(composition, "LLMClient", factory)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: runtime.initialize_dreaming(), range(16)))
    assert factory.call_count == 1
    assert runtime.dream_service.llm_client is client
    assert runtime.dream_scheduler.dream_service is runtime.dream_service
    runtime.close()
    client.close.assert_called_once()
    with pytest.raises(RuntimeError, match="closed KittRuntime"):
        runtime.initialize_dreaming()


def test_failed_dreaming_initialization_closes_client_without_partial_state(runtime, monkeypatch):
    from kitt.dreaming import service

    client = SimpleNamespace(close=Mock())
    monkeypatch.setattr(composition, "LLMClient", lambda profile: client)
    monkeypatch.setattr(service, "DreamingService", Mock(side_effect=ValueError("failed setup")))
    with pytest.raises(ValueError, match="failed setup"):
        runtime.initialize_dreaming()
    client.close.assert_called_once()
    assert runtime.dream_service is None
    assert runtime.dream_scheduler is None
    assert runtime.memory_repo is None


def test_disabled_dreaming_and_help_do_not_initialize(runtime, monkeypatch):
    from kitt.interface.tui.dream_commands import execute_dream_command

    factory = Mock(side_effect=AssertionError("unexpected provider construction"))
    monkeypatch.setattr(composition, "LLMClient", factory)
    assert "Show this help" in execute_dream_command(runtime, "/dream --help")
    runtime.config = replace(runtime.config, dream_enabled=False)
    assert execute_dream_command(runtime, "/dream --status") == "Dreaming Mode is disabled."
    factory.assert_not_called()


def test_extensions_are_shared_and_initialized_once(runtime, monkeypatch):
    from kitt.extensions import manager
    from kitt.agents import registry

    extensions, agents = object(), object()
    extension_factory = Mock(return_value=extensions)
    agent_factory = Mock(return_value=agents)
    monkeypatch.setattr(manager, "ExtensionManager", extension_factory)
    monkeypatch.setattr(registry, "AgentRegistry", agent_factory)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: runtime.initialize_extensions(), range(8)))
    extension_factory.assert_called_once()
    agent_factory.assert_called_once_with(extensions)
    assert runtime.agent_registry is runtime.children.agent_registry is runtime.registry.agent_registry
    runtime.close()
    with pytest.raises(RuntimeError, match="closed KittRuntime"):
        runtime.initialize_extensions()
