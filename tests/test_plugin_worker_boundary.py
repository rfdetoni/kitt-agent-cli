from __future__ import annotations

import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kitt.extensions.models import PluginManifest
from kitt.extensions.plugins import loader as loader_module
from kitt.extensions.plugins import worker as worker_module
from kitt.extensions.plugins.loader import PluginLoader
from kitt.extensions.plugins.worker import PluginWorkerClient, PluginWorkerSandbox


def test_external_manifest_cannot_select_host_process(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    manifest = PluginManifest(
        name="external-plugin", version="1.0.0", api_version="1",
        entrypoint="plugin:setup", permissions=set(),
        source="global", trusted_in_process=True,
    )
    loader = PluginLoader(workspace_root=str(tmp_path))
    marker = object()
    monkeypatch.setattr(loader, "_approved_digest", lambda _: "approved")
    monkeypatch.setattr(loader_module, "prepare_trusted_plugin_snapshot", lambda *_: tmp_path)
    monkeypatch.setattr(loader, "_validate_relative_local_imports", lambda *_: None)
    monkeypatch.setattr(loader, "_build_instance", lambda *_: marker)
    isolated = AsyncMock(return_value=marker)
    monkeypatch.setattr(loader, "_load_worker_async", isolated)

    assert asyncio.run(loader.load_async(manifest)) is marker
    isolated.assert_awaited_once_with(marker, tmp_path)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux worker plan")
@pytest.mark.parametrize("with_network", [False, True])
def test_workspace_write_is_scoped_and_preserves_network_policy(tmp_path, monkeypatch, with_network):
    workspace, snapshot, ipc = (tmp_path / name for name in ("workspace", "snapshot", "ipc"))
    home = ipc / "home"
    for path in (workspace, snapshot, home):
        path.mkdir(parents=True)
    permissions = {"filesystem.write"}
    if with_network:
        permissions.add("network")
    worker = PluginWorkerSandbox(workspace, permissions)
    probes = []

    def probe(*, network_isolated):
        probes.append(network_isolated)
        return "/usr/bin/bwrap"

    monkeypatch.setattr(worker._sandbox, "bubblewrap_executable", probe)
    plan = worker.plan(
        [sys.executable], snapshot_root=snapshot, ipc_dir=ipc, worker_home=home, env={},
    )
    assert probes == [not with_network]
    assert plan.strong and plan.network_isolated == (not with_network)
    assert ("--unshare-net" in plan.argv) == (not with_network)
    assert all(plan.argv[i + 1] in {str(workspace), str(home)} for i, arg in enumerate(plan.argv) if arg == "--bind")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux worker launch")
def test_missing_bubblewrap_never_starts_plugin_process(tmp_path, monkeypatch):
    home = tmp_path / "k"
    monkeypatch.setenv("KITT_HOME", str(home))
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    worker = PluginWorkerSandbox(tmp_path, set())
    monkeypatch.setattr(worker._sandbox, "bubblewrap_executable", lambda **_: None)
    client = PluginWorkerClient(plugin_name="p", sandbox=worker)

    def unexpected_process(*_args, **_kwargs):
        pytest.fail("Worker fell back to a host process")

    # The fixture is about the OS launch boundary, not Unix socket availability
    # in the CI sandbox. A placeholder is enough to exercise IPC cleanup.
    server = SimpleNamespace(
        bind=lambda path: Path(path).touch(),
        listen=lambda _: None,
        settimeout=lambda _: None,
        close=lambda: None,
    )
    monkeypatch.setattr(worker_module.socket, "socket", lambda *_: server)
    monkeypatch.setattr(worker_module.subprocess, "Popen", unexpected_process)
    with pytest.raises(RuntimeError, match="functional Bubblewrap"):
        client.start(snapshot_root=snapshot, manifest={}, config={})
    assert list((home / "ipc").iterdir()) == []


def test_unsupported_platform_does_not_return_a_process_plan(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_module, "sys", SimpleNamespace(platform="win32"))
    worker = PluginWorkerSandbox(tmp_path, set())
    with pytest.raises(RuntimeError, match="Linux Bubblewrap"):
        worker.plan(
            ["python"], snapshot_root=tmp_path, ipc_dir=tmp_path,
            worker_home=tmp_path, env={},
        )
