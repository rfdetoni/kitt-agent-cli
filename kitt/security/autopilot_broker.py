"""Trusted local Docker broker for autonomous workspace commands.

The agent connects only over a private Unix socket. Only the broker has the
Docker daemon socket. Guest workers receive neither socket nor host secrets.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import socketserver
import subprocess
import sys
import threading
from pathlib import Path, PurePosixPath
from typing import Any

from kitt.security.broker_client import (
    EXEC_PREINSTALLED,
    MAX_MESSAGE,
    MAX_OUTPUT,
    PROFILES,
    SOCKET_ENV,
    send,
)
from kitt.security.execution_sandbox import _TOOLCHAIN_IMAGES, ExecutionSandbox, shell_pipeline_argv
from kitt.security.toolchain_profile import (
    CONTAINER_HOME_ENV,
    container_env_arguments,
    container_toolchain_environment,
)
from kitt.tools.process_runner import ProcessRunner


def _check_command(command: Any) -> list[str]:
    if (not isinstance(command, list) or not command or len(command) > 128
            or sum(len(item) for item in command if isinstance(item, str)) > 65536
            or not all(isinstance(item, str) and item and "\x00" not in item for item in command)):
        raise ValueError("invalid bounded argv")
    return command


def _relative_cwd(value: Any, root: Path) -> str:
    if not isinstance(value, str) or len(value) > 2048 or "\x00" in value:
        raise ValueError("invalid cwd")
    requested = PurePosixPath(value or ".")
    if requested.is_absolute() or ".." in requested.parts:
        raise ValueError("cwd must stay inside workspace")
    resolved = (root / str(requested)).resolve()
    if not resolved.is_relative_to(root) or not resolved.is_dir():
        raise ValueError("cwd is outside workspace or absent")
    return "." if resolved == root else str(resolved.relative_to(root))


def host_workspace_from_mount(docker: str = "docker") -> str:
    """Trust Docker's own bind source for this broker's /workspace mount."""
    name = socket.gethostname()
    fmt = '{{range .Mounts}}{{if eq .Destination "/workspace"}}{{.Source}}{{end}}{{end}}'
    try:
        report = subprocess.run(
            [docker, "inspect", "--format", fmt, name],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("cannot inspect broker workspace bind") from exc
    if report.returncode != 0:
        raise ValueError("cannot discover broker workspace bind")
    source = report.stdout.decode("utf-8", "replace").strip()
    if not source or not Path(source).is_absolute() or source == "/":
        raise ValueError("broker workspace bind is missing or unsafe")
    return source


class DockerBroker:
    """Persistent, bounded Docker workers keyed by workspace/image/authority."""

    def __init__(self, host_workspace: str, docker: str = "docker", *, broker_root: str = "/workspace"):
        selected = host_workspace or host_workspace_from_mount(docker)
        if not selected or not Path(selected).is_absolute() or selected == "/":
            raise ValueError("broker host workspace must be an absolute, non-root path")
        if any(char in selected for char in (",", "\n", "\r")):
            raise ValueError("broker workspace source has unsafe Docker mount characters")
        self.host_workspace = selected
        self.root = Path(broker_root).resolve()
        if not self.root.is_dir():
            raise ValueError("broker requires workspace mounted at /workspace")
        self.docker = docker
        self.base_image = os.getenv(
            "KITT_BROKER_DEFAULT_IMAGE", "ghcr.io/rfdetoni/kitt-agent-cli:latest"
        )
        self.allowed_images = frozenset({self.base_image, *_TOOLCHAIN_IMAGES.values()})
        self.runner = ProcessRunner(str(self.root), max_output_bytes=MAX_OUTPUT)
        self.allow_network = os.getenv("KITT_BROKER_ALLOW_NETWORK", "").lower() == "true"
        self._lock_guard = threading.Lock()
        self._worker_locks: dict[str, threading.Lock] = {}

    def _call(self, command: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
        return subprocess.run(
            [self.docker, *command], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, check=False,
        )

    def _task_root(self, task_subdir: str | None) -> Path:
        if task_subdir is None:
            return self.root
        if not isinstance(task_subdir, str) or not re.fullmatch(
            r"\.autopilot-tasks/[0-9a-f]{32}", task_subdir
        ):
            raise PermissionError("invalid isolated task identifier")
        directory = self.root / task_subdir
        if (directory.is_symlink() or
                (self.root / ".autopilot-tasks").is_symlink() or
                not directory.is_dir() or
                not directory.resolve().is_relative_to(self.root)):
            raise PermissionError("untrusted isolated task directory")
        if (directory / ".git").is_symlink() or not (directory / ".git").is_file():
            raise PermissionError("isolated task must be a safe linked Git worktree")
        return directory

    def _worker_name(self, image: str, profile: str,
                     task_subdir: str | None = None) -> str:
        value = f"{self.host_workspace}\x00{image}\x00{profile}\x00{task_subdir or ''}"
        return "kitt-autopilot-" + hashlib.sha256(value.encode()).hexdigest()[:24]

    def _worker(self, image: str, profile: str,
                task_subdir: str | None = None,
                *, preinstalled_toolchain_only: bool = False) -> str:
        if image not in self.allowed_images or profile not in PROFILES:
            raise PermissionError("unapproved worker image or sandbox profile")
        if profile == "workspace-write+network" and not self.allow_network:
            raise PermissionError("network not delegated to the broker by operator")
        task_root = self._task_root(task_subdir)
        name = self._worker_name(image, profile, task_subdir)
        inspected = self._call(["image", "inspect", image, "--format", "{{.Id}}"])
        if inspected.returncode != 0:
            if preinstalled_toolchain_only:
                raise RuntimeError(
                    f"Required Docker toolchain image {image} is not installed; "
                    "preload it before offline verification."
                )
            if image not in _TOOLCHAIN_IMAGES.values():
                raise RuntimeError("operator must pre-pull the base broker image")
            pulled = self._call(["pull", image], timeout=600)
            if pulled.returncode != 0:
                raise RuntimeError("failed to prepare fixed toolchain image")
            inspected = self._call(["image", "inspect", image, "--format", "{{.Id}}"])
        if inspected.returncode != 0 or not inspected.stdout.strip():
            raise RuntimeError("unable to inspect approved Docker image")
        image_id = inspected.stdout.strip()
        probe = self._call(
            ["inspect", "--format", "{{index .Config.Labels \"dev.kitt.autopilot\"}}", name]
        )
        if probe.returncode == 0:
            if probe.stdout.strip() != b"true":
                raise PermissionError("worker name collision without KITT authority label")
            state = self._call(
                ["inspect", "--format",
                 "{{.State.Running}}|{{.Image}}|{{.HostConfig.NetworkMode}}|{{.HostConfig.ReadonlyRootfs}}", name]
            )
            network = "bridge" if profile == "workspace-write+network" else "none"
            expected = b"true|" + image_id + b"|" + network.encode() + b"|true"
            if state.returncode == 0 and state.stdout.strip() == expected:
                return name
            removed = self._call(["rm", "-f", name])
            if removed.returncode != 0:
                raise RuntimeError("stale sandbox worker could not be removed")
        st = task_root.stat()
        source_path = (
            self.host_workspace if task_subdir is None
            else str(Path(self.host_workspace) / task_subdir)
        )
        command = [
            "run", "-d", "--rm", "--init", "--name", name,
            "--label", "dev.kitt.autopilot=true",
            "--pull=never", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--pids-limit=256",
            "--memory=4g", "--cpus=2",
            "--network", "bridge" if profile == "workspace-write+network" else "none",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=1g",
            "--tmpfs", "/home/kitt:rw,nosuid,nodev,size=1g,mode=1777",
            *container_env_arguments(CONTAINER_HOME_ENV),
            "--user", f"{st.st_uid}:{st.st_gid}",
            "--mount", (
                f"type=bind,src={source_path},dst=/workspace"
                + (",readonly" if profile == "read-only" else "")
            ),
            "--workdir", "/workspace",
        ]
        if (task_root / ".kitt").is_symlink() or (task_root / ".kitt").is_file():
            raise PermissionError("KITT control-plane path cannot be a symlink or file")
        # Always mask KITT control-plane data, including when it was absent
        # when this container was first created.
        command.extend(["--mount", "type=tmpfs,dst=/workspace/.kitt"])
        command.extend(["--entrypoint", "/usr/bin/env", image, "sleep", "infinity"])
        launched = self._call(command, timeout=90)
        if launched.returncode != 0:
            raise RuntimeError("unable to start sandbox worker: " +
                               launched.stderr.decode(errors="replace")[-350:])
        return name

    def execute(
        self, request: dict[str, Any], *, preinstalled_toolchain_only: bool = False,
    ) -> dict[str, Any]:
        profile = request.get("profile")
        if profile not in PROFILES:
            raise PermissionError("sandbox profile not delegated")
        argv = _check_command(request.get("argv"))
        task_subdir = request.get("task_subdir")
        task_root = self._task_root(task_subdir)
        cwd = _relative_cwd(request.get("cwd", "."), task_root)
        raw_timeout = request.get("timeout", 120)
        if type(raw_timeout) is not int or not 1 <= raw_timeout <= 3600:
            raise ValueError("invalid command timeout")
        image = ExecutionSandbox._select_toolchain_image(
            self.base_image, argv, task_root / cwd
        )
        name = self._worker_name(image, profile, task_subdir)
        with self._lock_guard:
            worker_lock = self._worker_locks.setdefault(name, threading.Lock())
        with worker_lock:
            name = self._worker(
                image, profile, task_subdir, preinstalled_toolchain_only=preinstalled_toolchain_only,
            )
            # Plan after worker authority has been checked. Existing Docker
            # workers do not need rebuilding: only this exec uses the env.
            try:
                tool_env, _ = container_toolchain_environment(
                    task_root, task_root / cwd, argv, writable=profile != "read-only",
                    network_isolated=profile != "workspace-write+network",
                    sealed_npm_config=preinstalled_toolchain_only,
                )
            except (OSError, ValueError) as exc:
                raise RuntimeError("Cannot prepare the workspace-local broker toolchain cache") from exc
            # The model supplies argv and relative cwd, never Docker arguments.
            command = [
                self.docker, "exec", "-w", str(PurePosixPath("/workspace") / cwd),
                *container_env_arguments(tool_env), name, *shell_pipeline_argv(argv),
            ]
            result = self.runner.run(
                command, cwd=self.root, timeout_seconds=raw_timeout,
                sandbox_profile="full-access",
            )
            if result.timed_out:
                # Kill the worker as well: Docker exec can outlive its CLI process.
                self._call(["rm", "-f", name], timeout=15)
        return {
            "returncode": result.returncode if not result.timed_out else 124,
            "stdout": result.stdout[:MAX_OUTPUT],
            "stderr": result.stderr[:MAX_OUTPUT],
        }


class BrokerHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        line = self.rfile.readline(MAX_MESSAGE + 1)
        try:
            if not line or len(line) > MAX_MESSAGE or not line.endswith(b"\n"):
                raise ValueError("request too large or incomplete")
            data = json.loads(line)
            if not isinstance(data, dict):
                raise ValueError("request must be object")
            if data.get("op") == "ping":
                answer = {"returncode": 0, "stdout": "pong", "stderr": ""}
            elif data.get("op") in ("exec", EXEC_PREINSTALLED):
                answer = self.server.broker.execute(
                    data, preinstalled_toolchain_only=data["op"] == EXEC_PREINSTALLED,
                )
            else:
                raise ValueError("unrecognized broker action")
        except Exception as exc:
            answer = {"returncode": 125, "stdout": "", "stderr": str(exc)[:500]}
        self.wfile.write(json.dumps(answer).encode("utf-8") + b"\n")


class BrokerServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, sock_path: str, broker: DockerBroker):
        self.broker = broker
        super().__init__(sock_path, BrokerHandler)

    def verify_request(self, request, client_address) -> bool:
        del client_address
        if os.name == "posix" and hasattr(socket, "SO_PEERCRED"):
            try:
                import struct
                cred = request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                _pid, uid, _gid = struct.unpack("3i", cred)
                return uid in (0, os.geteuid())
            except OSError:
                return False
        return True


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("serve", "ping", "client"))
    parser.add_argument("payload", nargs="?")
    options = parser.parse_args()
    socket_path = os.getenv(SOCKET_ENV, "/run/kitt-broker/exec.sock")
    if options.command == "serve":
        path = Path(socket_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.unlink()
        broker = DockerBroker(os.getenv("KITT_BROKER_HOST_WORKSPACE", ""))
        with BrokerServer(socket_path, broker) as server:
            os.chmod(socket_path, 0o600)
            server.serve_forever()
        return 0
    if options.command == "ping":
        response = send(socket_path, {"op": "ping"})
        return 0 if response.get("stdout") == "pong" else 1
    if not options.payload or len(options.payload) > MAX_MESSAGE:
        return 125
    payload = json.loads(options.payload)
    payload["op"] = EXEC_PREINSTALLED if payload.get("op") == EXEC_PREINSTALLED else "exec"
    response = send(socket_path, payload, timeout=float(payload.get("timeout", 120)) + 15)
    sys.stdout.write(str(response.get("stdout", "")))
    sys.stderr.write(str(response.get("stderr", "")))
    return int(response.get("returncode", 125))


if __name__ == "__main__":
    raise SystemExit(main())
