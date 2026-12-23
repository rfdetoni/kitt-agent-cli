from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kitt.domain.maven import workspace_maven_script
from kitt.domain.redaction import redact
from kitt.security.authority_snapshot import (
    capture_authority_snapshot,
    validate_authority_snapshot,
)
from kitt.tools.process_runner import ProcessResult, ProcessRunner, sandbox_subprocess_env


_MAX_STDIN_BYTES = 64 * 1024
_DEFAULT_EVENT_BYTES = 256 * 1024


@contextmanager
def _shell_lock(lock, deadline, cancellation):
    while not lock.acquire(timeout=0.05):
        if cancellation is not None and cancellation.cancelled:
            raise TimeoutError("persistent shell wait cancelled")
        if time.monotonic() >= deadline:
            raise TimeoutError("persistent shell wait timed out")
    try:
        yield
    finally:
        lock.release()


@dataclass
class _ManagedProcess:
    process_id: str
    process: subprocess.Popen
    plan: Any
    conversation_id: str
    origin_turn_id: str
    authority_snapshot: dict[str, Any]
    started_at: float
    executable: str
    events: deque[dict[str, Any]]
    private_shell: bool = False
    event_bytes: int = 0
    sequence: int = 0
    exit_recorded: bool = False
    cleanup_done: bool = False


class ManagedProcessManager:
    """Workspace-scoped lifecycle for bounded background processes."""

    def __init__(
        self,
        runner: ProcessRunner,
        registry: Any,
        *,
        workspace_id: str,
        ledger: Any = None,
        max_event_bytes: int = _DEFAULT_EVENT_BYTES,
    ) -> None:
        self.runner = runner
        self.registry = registry
        self.workspace_id = str(workspace_id or "")
        self.ledger = ledger
        self.max_event_bytes = max(4096, int(max_event_bytes))
        self._lock = threading.RLock()
        self._sessions: dict[str, _ManagedProcess] = {}
        self._shell_sessions: dict[tuple[str, str, str], str] = {}
        self._shell_locks: dict[str, threading.Lock] = {}
        self._worktree_managers: dict[Path, ManagedProcessManager] = {}
        self._retired_worktrees: set[Path] = set()
        self._closed = False

    def for_worktree(self, root: Path):
        root = Path(root).resolve()
        with self._lock:
            if self._closed:
                raise RuntimeError("managed process manager is closed")
            if root in self._retired_worktrees:
                raise RuntimeError("task worktree is being abandoned")
            manager = self._worktree_managers.get(root)
            if manager is None:
                manager = ManagedProcessManager(ProcessRunner(str(root)), self.registry,
                                                workspace_id=self.workspace_id, ledger=self.ledger,
                                                max_event_bytes=self.max_event_bytes)
                self._worktree_managers[root] = manager
            return manager

    def close_worktree(self, root: Path):
        root = Path(root).resolve()
        with self._lock:
            self._retired_worktrees.add(root)
            manager = self._worktree_managers.pop(root, None)
        if manager is not None:
            manager.close()

    def run_shell(self, argv, *, conversation_id, turn_id, security_context,
                  cwd=None, timeout_seconds=120, sandbox_profile="workspace-write",
                  require_strong_sandbox=False, cancellation=None,
                  autonomous_git_write=False, prefer_docker_toolchain=False,
                  ephemeral_maven_settings=False, preinstalled_toolchain_only=False):
        """Run one approved script in a conversation-bound managed shell."""
        if len(argv) != 3 or argv[:2] != ["sh", "-c"]:
            raise ValueError("persistent shell requires sh -c and one script")
        security_context.assert_scope(self.workspace_id, conversation_id)
        if cwd not in (None, "", "."):
            raise ValueError("persistent shell starts in the workspace; use cd inside the script")
        shell_key = (conversation_id, security_context.principal_type, security_context.principal_id)
        with self._lock:
            if self._closed:
                raise RuntimeError("managed process manager is closed")
            lock = self._shell_locks.setdefault(conversation_id, threading.Lock())
        started = time.monotonic()
        deadline = started + max(1, min(int(timeout_seconds), 3600))
        with _shell_lock(lock, deadline, cancellation):
            with self._lock:
                process_id = self._shell_sessions.get(shell_key)
            session = self._get(process_id) if process_id else None
            if session is not None:
                if session.plan.profile != sandbox_profile:
                    # Retire the old worker before changing egress authority;
                    # never run an offline action in a retained online shell.
                    ProcessRunner._terminate_tree(session.process)
                    if session.process.poll() is None:
                        raise PermissionError("cannot retire persistent shell with previous sandbox profile")
                    self._cleanup_plan(session)
                    with self._lock:
                        self._shell_sessions.pop(shell_key, None)
                    session = None
                elif session.process.poll() is not None:
                    session = None
                else:
                    self._validate_control(session, security_context)
            if session is None:
                info = self.start(argv=["sh"], conversation_id=conversation_id,
                                  turn_id=turn_id, security_context=security_context,
                                  sandbox_profile=sandbox_profile,
                                  require_strong_sandbox=require_strong_sandbox,
                                  autonomous_git_write=autonomous_git_write,
                                  prefer_docker_toolchain=prefer_docker_toolchain,
                                  ephemeral_maven_settings=ephemeral_maven_settings,
                                  preinstalled_toolchain_only=preinstalled_toolchain_only,
                                  private_shell=True)
                process_id = info["process_id"]
                session = self._get(process_id)
                if session.process.stdin is None:
                    raise RuntimeError("persistent shell is not accepting stdin")
                # Keep completion markers on the original streams even if a
                # script persistently redirects standard output or error.
                session.process.stdin.write(
                    b'exec 8>&1 9>&2\n'
                    b'if [ -n "${KITT_WORKSPACE_PACKAGE_BINS:-}" ]; then '
                    b'export PATH="$KITT_WORKSPACE_PACKAGE_BINS:$PATH"; fi\n'
                )
                session.process.stdin.flush()
                with self._lock:
                    self._shell_sessions[shell_key] = process_id
            if require_strong_sandbox and not session.plan.strong:
                raise PermissionError("persistent shell lacks the required strong sandbox")
            token = uuid.uuid4().hex
            prefix = "\x1eKITT_" + token
            suffix = "\x1f"
            # A fresh name prevents normal shell variables from colliding with
            # the status value while keeping shell state in the parent process.
            status_var = "_kitt_" + token
            script = argv[2]
            if (
                session.plan.backend in {"docker", "broker"}
                and sandbox_profile in {"workspace-write", "workspace-write+network"}
            ):
                script = workspace_maven_script(script, Path("/workspace"))
            # The parent shell reads its control frames from stdin. Keep that
            # pipe private from each noninteractive action (otherwise e.g.
            # bare cat/read blocks until the whole tool deadline), while
            # explicit input redirections and pipelines still work.
            action = "eval " + shlex.quote(script) + " </dev/null"
            if "|" in script:
                # A previous action may have changed shell options. Require
                # pipefail for this frame and fail closed on older shells
                # where no capable interpreter was available at startup.
                action = ("if (set -o pipefail) >/dev/null 2>&1; then "
                          "set -o pipefail; " + action +
                          "; else command printf '%s\\n' 'KITT: shell lacks pipefail; execute stages separately.' >&2; (exit 125); fi")
            command = (action + "; " + status_var + "=$?; "
                       + "command printf '\\036KITT_" + token + ":%s\\037' \"$" + status_var + "\" >&8; "
                       + "command printf '\\036KITT_" + token + "\\037' >&9; unset " + status_var + "\n")
            self._validate_control(session, security_context)
            if session.process.stdin is None:
                raise RuntimeError("persistent shell is not accepting stdin")
            cursor = session.sequence
            payload = memoryview(command.encode("utf-8"))
            descriptor = session.process.stdin.fileno()
            os.set_blocking(descriptor, False)
            while payload:
                if ((cancellation is not None and cancellation.cancelled)
                        or time.monotonic() >= deadline):
                    ProcessRunner._terminate_tree(session.process)
                    return ProcessResult(list(argv), -1, "", "", (time.monotonic() - started) * 1000,
                                         timed_out=not (cancellation is not None and cancellation.cancelled),
                                         cancelled=bool(cancellation is not None and cancellation.cancelled),
                                         sandbox_profile=session.plan.profile,
                                         sandbox_backend=session.plan.backend, sandbox_strong=session.plan.strong,
                                         sandbox_network_isolated=session.plan.network_isolated)
                try:
                    payload = payload[os.write(descriptor, payload):]
                except BlockingIOError:
                    time.sleep(0.01)
            streams = {"stdout": "", "stderr": ""}
            truncated = False
            status = None
            timed_out = cancelled = False
            exited_at = None
            while True:
                page = self.read(process_id, security_context=security_context, after_seq=cursor, limit=500, _private_shell=True)
                if page["events"] and page["events"][0]["seq"] > cursor + 1:
                    truncated = True
                cursor = page["next_seq"]
                for event in page["events"]:
                    stream = event["stream"]
                    streams[stream] += event["content"]
                    if len(streams[stream]) > self.max_event_bytes * 2:
                        streams[stream] = streams[stream][-self.max_event_bytes:]
                        truncated = True
                match = re.search(re.escape(prefix) + r":(\d+)" + re.escape(suffix), streams["stdout"])
                err_marker = prefix + suffix
                if match and err_marker in streams["stderr"]:
                    status = int(match.group(1))
                    truncated |= bool(streams["stdout"][match.end():] or streams["stderr"].split(err_marker, 1)[1])
                    streams["stdout"] = streams["stdout"][:match.start()]
                    streams["stderr"] = streams["stderr"].split(err_marker, 1)[0]
                    break
                if not page["running"]:
                    if exited_at is None:
                        exited_at = time.monotonic()
                    elif time.monotonic() - exited_at >= 0.1:
                        status = page["returncode"] if page["returncode"] is not None else 1
                        truncated = True  # Shell exited before both stream delimiters.
                        break
                if cancellation is not None and cancellation.cancelled:
                    cancelled = True
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                time.sleep(0.01)
            if timed_out or cancelled:
                ProcessRunner._terminate_tree(session.process)
                status = -1
            return ProcessResult(
                list(argv), int(status), redact(streams["stdout"]), redact(streams["stderr"]),
                (time.monotonic() - started) * 1000, timed_out=timed_out,
                cancelled=cancelled, truncated=truncated,
                stdout_total_bytes=len(streams["stdout"].encode("utf-8")),
                stderr_total_bytes=len(streams["stderr"].encode("utf-8")),
                sandbox_profile=session.plan.profile, sandbox_backend=session.plan.backend,
                sandbox_strong=session.plan.strong,
                sandbox_network_isolated=session.plan.network_isolated,
                sandbox_reason=session.plan.reason,
            )

    def _ledger(self):
        if self.ledger is not None:
            return self.ledger
        processor = getattr(self.registry, "_processor", None)
        return getattr(processor, "event_ledger", None)

    def _append_event(
        self,
        session: _ManagedProcess,
        event_type: str,
        payload: dict[str, Any],
        *,
        turn_id: str | None = None,
    ) -> None:
        ledger = self._ledger()
        if ledger is None:
            return
        ledger.append_event(
            session.conversation_id,
            event_type,
            payload,
            turn_id=turn_id or session.origin_turn_id,
            source="managed-process",
            durability="DURABLE",
            replayable=True,
        )

    def _buffer_event(
        self,
        session: _ManagedProcess,
        *,
        stream: str,
        content: str,
    ) -> None:
        safe = str(content or "") if session.private_shell else redact(str(content or ""))
        if not safe:
            return
        encoded = safe.encode("utf-8", errors="replace")
        with self._lock:
            session.sequence += 1
            item = {
                "seq": session.sequence,
                "stream": stream,
                "content": safe,
                "created_at": time.time(),
            }
            # Persist before exposing the Observation through process.read.
            if not session.private_shell:
                self._append_event(
                    session, "PROCESS_OUTPUT",
                    {"process_id": session.process_id, "seq": session.sequence,
                     "stream": stream, "content": safe},
                )
            session.events.append(item)
            session.event_bytes += len(encoded)
            while session.events and session.event_bytes > self.max_event_bytes:
                old = session.events.popleft()
                session.event_bytes = max(
                    0,
                    session.event_bytes
                    - len(
                        str(old.get("content") or "").encode(
                            "utf-8",
                            errors="replace",
                        )
                    ),
                )

    def _reader(
        self,
        session: _ManagedProcess,
        pipe,
        stream: str,
    ) -> None:
        try:
            while True:
                # BufferedReader.read waits for the full buffer or EOF, which
                # hides short output from long-running interactive processes.
                chunk = pipe.read1(4096) if hasattr(pipe, "read1") else pipe.read(4096)
                if not chunk:
                    break
                self._buffer_event(
                    session,
                    stream=stream,
                    content=chunk.decode("utf-8", errors="replace"),
                )
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def _cleanup_plan(self, session: _ManagedProcess) -> None:
        with self._lock:
            if session.cleanup_done:
                return
            session.cleanup_done = True
        try:
            self.runner.sandbox.cleanup(session.plan)
        except Exception:
            pass

    def _waiter(self, session: _ManagedProcess) -> None:
        returncode = session.process.wait()
        with self._lock:
            if session.exit_recorded:
                self._cleanup_plan(session)
                return
            session.exit_recorded = True
        self._append_event(
            session,
            "PROCESS_EXIT",
            {
                "process_id": session.process_id,
                "returncode": int(returncode),
                "duration_ms": max(
                    0.0,
                    (time.monotonic() - session.started_at) * 1000.0,
                ),
            },
        )
        self._cleanup_plan(session)

    def _authority(
        self,
        security_context,
        *,
        sandbox_profile: str,
    ) -> dict[str, Any]:
        policy = getattr(self.registry, "policy", None)
        approval = getattr(self.registry, "approval_manager", None)
        autonomy = getattr(policy, "autonomy", None)
        if policy is None or approval is None or autonomy is None:
            raise PermissionError(
                "managed process requires attached policy and approval authority"
            )
        return capture_authority_snapshot(
            security_context,
            policy=policy,
            autonomy=autonomy,
            approval_manager=approval,
            sandbox_profile=sandbox_profile,
        )

    def _get(self, process_id: str) -> _ManagedProcess:
        with self._lock:
            session = self._sessions.get(str(process_id or ""))
        if session is None:
            raise KeyError(f"managed process not found: {process_id}")
        return session

    def _validate_control(
        self,
        session: _ManagedProcess,
        security_context,
    ) -> None:
        if security_context is None:
            raise PermissionError("ExecutionSecurityContext is required")
        security_context.assert_scope(
            self.workspace_id,
            session.conversation_id,
        )
        snapshot = session.authority_snapshot.get("snapshot") or {}
        original_turn = str(snapshot.get("turn_id") or session.origin_turn_id)
        original_context = security_context.with_turn(original_turn)
        validate_authority_snapshot(
            session.authority_snapshot,
            original_context,
            policy=self.registry.policy,
            autonomy=self.registry.policy.autonomy,
            approval_manager=self.registry.approval_manager,
            sandbox_profile=str(snapshot.get("sandbox_profile") or "workspace-write"),
        )

    def start(
        self,
        *,
        argv: list[str],
        conversation_id: str,
        turn_id: str,
        security_context,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        sandbox_profile: str = "workspace-write",
        require_strong_sandbox: bool = False,
        autonomous_git_write: bool = False,
        prefer_docker_toolchain: bool = False,
        ephemeral_maven_settings: bool = False,
        preinstalled_toolchain_only: bool = False,
        private_shell: bool = False,
    ) -> dict[str, Any]:
        if self._closed:
            raise RuntimeError("managed process manager is closed")
        if (not argv or not isinstance(argv[0], str) or not argv[0]
                or not all(isinstance(item, str) and "\x00" not in item for item in argv)):
            raise ValueError("argv requires a non-empty executable and string arguments without NUL bytes")
        resolved_cwd = self.runner.validate_cwd(cwd)
        plan = self.runner.sandbox.plan(
            argv,
            resolved_cwd,
            profile=sandbox_profile,
            require_strong=require_strong_sandbox,
            autonomous_git_write=autonomous_git_write,
            prefer_docker_toolchain=prefer_docker_toolchain,
            **({"ephemeral_maven_settings": True} if ephemeral_maven_settings else {}),
            **({"preinstalled_toolchain_only": True} if preinstalled_toolchain_only else {}),
        )
        authority = self._authority(
            security_context,
            sandbox_profile=plan.profile,
        )
        process_env = sandbox_subprocess_env(plan, env)
        kwargs: dict[str, Any] = {
            "cwd": plan.host_cwd,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": False,
            "shell": False,
            "close_fds": True,
            "restore_signals": True,
            "env": process_env,
        }
        if os.name != "nt":
            kwargs["start_new_session"] = True
        else:
            kwargs["creationflags"] = getattr(
                subprocess,
                "CREATE_NEW_PROCESS_GROUP",
                0,
            )

        try:
            proc = subprocess.Popen(plan.argv, **kwargs)
        except Exception:
            self.runner.sandbox.cleanup(plan)
            raise

        process_id = f"proc_{uuid.uuid4().hex}"
        session = _ManagedProcess(
            process_id=process_id,
            process=proc,
            plan=plan,
            conversation_id=conversation_id,
            origin_turn_id=turn_id,
            authority_snapshot=authority,
            started_at=time.monotonic(),
            executable=Path(str(argv[0])).name,
            events=deque(),
            private_shell=private_shell,
        )
        with self._lock:
            self._sessions[process_id] = session

        self._append_event(
            session,
            "PROCESS_STARTED",
            {
                "process_id": process_id,
                "executable": session.executable,
                "sandbox_profile": plan.profile,
                "sandbox_backend": plan.backend,
                "sandbox_strong": bool(plan.strong),
                "network_isolated": bool(plan.network_isolated),
            },
        )
        for pipe, stream in (
            (proc.stdout, "stdout"),
            (proc.stderr, "stderr"),
        ):
            threading.Thread(
                target=self._reader,
                args=(session, pipe, stream),
                name=f"kitt-{process_id}-{stream}",
                daemon=True,
            ).start()
        threading.Thread(
            target=self._waiter,
            args=(session,),
            name=f"kitt-{process_id}-wait",
            daemon=True,
        ).start()

        return {
            "process_id": process_id,
            "pid": proc.pid,
            "running": True,
            "sandbox_profile": plan.profile,
            "sandbox_backend": plan.backend,
            "sandbox_strong": bool(plan.strong),
            "network_isolated": bool(plan.network_isolated),
        }

    def read(
        self,
        process_id: str,
        *,
        security_context,
        after_seq: int = 0,
        limit: int = 100,
        _private_shell: bool = False,
    ) -> dict[str, Any]:
        session = self._get(process_id)
        if session.private_shell and not _private_shell:
            raise PermissionError("persistent shell output is available only through its approved command")
        if session.private_shell:
            self._validate_control(session, security_context)
        security_context.assert_scope(
            self.workspace_id,
            session.conversation_id,
        )
        bounded = max(1, min(int(limit), 500))
        cursor = max(0, int(after_seq))
        with self._lock:
            events = [
                dict(item)
                for item in session.events
                if int(item.get("seq") or 0) > cursor
            ][:bounded]
            latest = int(events[-1]["seq"]) if events else cursor
        return {
            "process_id": process_id,
            "running": session.process.poll() is None,
            "returncode": session.process.poll(),
            "events": events,
            "next_seq": latest,
        }

    def stdin(
        self,
        process_id: str,
        data: str,
        *,
        security_context,
        turn_id: str,
    ) -> dict[str, Any]:
        session = self._get(process_id)
        if session.private_shell:
            raise PermissionError("persistent shell input requires an approved command")
        self._validate_control(session, security_context)
        raw = str(data or "").encode("utf-8")
        if len(raw) > _MAX_STDIN_BYTES:
            raise ValueError("managed process stdin exceeds 64 KiB")
        if session.process.poll() is not None or session.process.stdin is None:
            raise RuntimeError("managed process is not accepting stdin")
        session.process.stdin.write(raw)
        session.process.stdin.flush()
        self._append_event(
            session,
            "PROCESS_STDIN",
            {
                "process_id": process_id,
                "bytes_count": len(raw),
            },
            turn_id=turn_id,
        )
        return {"process_id": process_id, "bytes_written": len(raw)}

    def signal(
        self,
        process_id: str,
        signal_name: str,
        *,
        security_context,
        turn_id: str,
    ) -> dict[str, Any]:
        session = self._get(process_id)
        if session.private_shell:
            raise PermissionError("persistent shell control requires an approved command")
        self._validate_control(session, security_context)
        name = str(signal_name or "").strip().upper()
        allowed = {
            "INT": signal.SIGINT,
            "TERM": signal.SIGTERM,
        }
        if hasattr(signal, "SIGSTOP"):
            allowed["STOP"] = signal.SIGSTOP
        if hasattr(signal, "SIGCONT"):
            allowed["CONT"] = signal.SIGCONT
        if name not in allowed:
            raise ValueError(
                "signal must be one of " + ", ".join(sorted(allowed))
            )
        if session.process.poll() is not None:
            raise RuntimeError("managed process already exited")
        sig = allowed[name]
        if os.name != "nt":
            os.killpg(session.process.pid, sig)
        else:
            session.process.send_signal(sig)
        self._append_event(
            session,
            "PROCESS_SIGNAL",
            {"process_id": process_id, "signal": name},
            turn_id=turn_id,
        )
        return {"process_id": process_id, "signal": name}

    def resume(
        self,
        process_id: str,
        *,
        security_context,
        turn_id: str,
    ) -> dict[str, Any]:
        if not hasattr(signal, "SIGCONT"):
            raise RuntimeError("process resume is not supported on this platform")
        return self.signal(
            process_id,
            "CONT",
            security_context=security_context,
            turn_id=turn_id,
        )

    def stop(
        self,
        process_id: str,
        *,
        security_context,
        turn_id: str,
    ) -> dict[str, Any]:
        session = self._get(process_id)
        if session.private_shell:
            raise PermissionError("persistent shell control requires an approved command")
        self._validate_control(session, security_context)
        if session.process.poll() is None:
            self._append_event(
                session,
                "PROCESS_STOP_REQUESTED",
                {"process_id": process_id},
                turn_id=turn_id,
            )
            ProcessRunner._terminate_tree(session.process)
        return {
            "process_id": process_id,
            "running": session.process.poll() is None,
            "returncode": session.process.poll(),
        }

    def close(self) -> None:
        self._closed = True
        with self._lock:
            sessions = list(self._sessions.values())
            children = list(self._worktree_managers.values())
            self._worktree_managers.clear()
        for child in children:
            child.close()
        for session in sessions:
            if session.process.poll() is None:
                ProcessRunner._terminate_tree(session.process)
            self._cleanup_plan(session)


__all__ = ["ManagedProcessManager"]
