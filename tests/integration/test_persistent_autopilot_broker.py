"""Real Docker smoke for broker persistence, resource boundaries and recovery."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from kitt.security.autopilot_broker import DockerBroker


@pytest.mark.skipif(
    os.environ.get("KITT_CONTAINER_RUNTIME") != "docker",
    reason="Docker integration job only",
)
def test_broker_worker_reuse_isolation_and_reprovision(tmp_path: Path, monkeypatch):
    if not shutil.which("docker"):
        pytest.skip("docker CLI unavailable")
    root = tmp_path / "workspace"
    root.mkdir()
    (root / ".kitt").mkdir()
    (root / ".kitt" / "secret").write_text("CONTROL_PLANE")
    monkeypatch.setenv("KITT_BROKER_DEFAULT_IMAGE", "alpine:latest")
    monkeypatch.delenv("KITT_BROKER_ALLOW_NETWORK", raising=False)
    broker = DockerBroker(str(root), broker_root=str(root))
    worker = broker._worker_name("alpine:latest", "workspace-write")
    readonly = broker._worker_name("alpine:latest", "read-only")
    try:
        first = broker.execute({
            "profile": "workspace-write",
            "argv": ["sh", "-c", "mkdir -p /home/kitt/cache; printf reusable > /home/kitt/cache/item"],
        })
        assert first["returncode"] == 0, first["stderr"]
        second = broker.execute({
            "profile": "workspace-write",
            "argv": ["sh", "-c", "test -f /home/kitt/cache/item "
                     "&& grep -q reusable /home/kitt/cache/item "
                     "&& test ! -e .kitt/secret && test ! -e /var/run/docker.sock "
                     "&& printf passed > proof"],
        })
        assert second["returncode"] == 0, second["stderr"]
        assert (root / "proof").read_text() == "passed"
        forbidden = broker.execute({
            "profile": "read-only", "argv": ["sh", "-c", "touch forbidden"],
        })
        assert forbidden["returncode"] != 0
        assert not (root / "forbidden").exists()
        with pytest.raises(PermissionError, match="network"):
            broker.execute({
                "profile": "workspace-write+network",
                "argv": ["sh", "-c", "true"],
            })
        broker._call(["rm", "-f", worker])
        recovered = broker.execute({
            "profile": "workspace-write",
            "argv": ["sh", "-c", "printf restarted > after-recovery"],
        })
        assert recovered["returncode"] == 0, recovered["stderr"]
        assert (root / "after-recovery").read_text() == "restarted"
        assert (root / ".kitt" / "secret").read_text() == "CONTROL_PLANE"
    finally:
        broker._call(["rm", "-f", worker])
        broker._call(["rm", "-f", readonly])


@pytest.mark.skipif(
    os.environ.get("KITT_CONTAINER_RUNTIME") != "docker",
    reason="Docker integration job only",
)
def test_broker_task_worker_cannot_read_parent_workspace(tmp_path: Path, monkeypatch):
    if not shutil.which("docker"):
        pytest.skip("docker CLI unavailable")
    root = tmp_path / "workspace"
    task_id = "a" * 32
    task_rel = f".autopilot-tasks/{task_id}"
    task = root / task_rel
    task.mkdir(parents=True)
    (task / ".git").write_text("gitdir: /private/root/.git/worktrees/1")
    (task / "task.txt").write_text("task")
    (root / "secret.txt").write_text("BASE_SECRET")
    monkeypatch.setenv("KITT_BROKER_DEFAULT_IMAGE", "alpine:latest")
    broker = DockerBroker(str(root), broker_root=str(root))
    name = broker._worker_name("alpine:latest", "workspace-write", task_rel)
    try:
        reply = broker.execute({
            "task_subdir": task_rel,
            "profile": "workspace-write",
            "argv": ["sh", "-c", "test -f task.txt && test ! -e secret.txt "
                     "&& test ! -e /var/run/docker.sock && printf only_task > changed.txt"],
        })
        assert reply["returncode"] == 0, reply["stderr"]
        assert (task / "changed.txt").read_text() == "only_task"
        assert not (root / "changed.txt").exists()
        assert (root / "secret.txt").read_text() == "BASE_SECRET"
        with pytest.raises(PermissionError):
            broker.execute({
                "task_subdir": "../outside",
                "profile": "workspace-write", "argv": ["sh", "-c", "true"],
            })
    finally:
        broker._call(["rm", "-f", name])


@pytest.mark.skipif(
    os.environ.get("KITT_CONTAINER_RUNTIME") != "docker",
    reason="Docker integration job only",
)
def test_broker_workspace_cache_crosses_worker_network_profiles(tmp_path: Path, monkeypatch):
    if not shutil.which("docker"):
        pytest.skip("docker CLI unavailable")
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv("KITT_BROKER_DEFAULT_IMAGE", "alpine:latest")
    monkeypatch.setenv("KITT_AUTOPILOT_IMAGE", "alpine:latest")
    monkeypatch.setenv("KITT_BROKER_ALLOW_NETWORK", "true")
    broker = DockerBroker(str(root), broker_root=str(root))
    online, offline = "workspace-write+network", "workspace-write"
    names = [broker._worker_name("alpine:latest", profile) for profile in (online, offline)]
    try:
        # Exercise actual bind and exec env transport without package downloads
        # or requiring uv in the existing Alpine smoke fixture.
        first = broker.execute({
            "profile": online,
            "argv": ["sh", "-c", (
                'true uv && test -z "$UV_OFFLINE" '
                '&& printf cache-proof > "$UV_CACHE_DIR/proof"'
            )],
        }, preinstalled_toolchain_only=True)
        assert first["returncode"] == 0, first["stderr"]
        second = broker.execute({
            "profile": offline,
            "argv": ["sh", "-c", (
                'true uv && test "$UV_OFFLINE" = true '
                '&& test ! -e /var/run/docker.sock && cat "$UV_CACHE_DIR/proof"'
            )],
        }, preinstalled_toolchain_only=True)
        assert second["returncode"] == 0, second["stderr"]
        assert second["stdout"] == "cache-proof"
        assert (root / ".kitt-toolchain-cache/python/uv/proof").read_text() == "cache-proof"
    finally:
        for name in names:
            broker._call(["rm", "-f", name])
