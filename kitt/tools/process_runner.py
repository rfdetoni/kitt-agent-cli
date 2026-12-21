from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from kitt.core.cancellation import CancellationToken
from kitt.security.execution_sandbox import ExecutionSandbox, SandboxPlan, SandboxProfile
from kitt.security.toolchain_profile import sanitize_toolchain_environment


@dataclass(frozen=True)
class ProcessResult:
    argv: List[str]
    returncode: int
    stdout: str
    stderr: str
    duration_ms: float
    timed_out: bool = False
    cancelled: bool = False
    truncated: bool = False
    stdout_total_bytes: int = 0
    stderr_total_bytes: int = 0
    sandbox_profile: str = "full-access"
    sandbox_backend: str = "none"
    sandbox_strong: bool = False
    sandbox_network_isolated: bool = False
    sandbox_reason: str = ""


_SECRET_ENV_RE = re.compile(
    r"(?i)(^|_)(TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE_?KEY|"
    r"CREDENTIAL|ACCESS_?KEY|AUTH_?TOKEN|REFRESH_?TOKEN)($|_)"
)
_DANGEROUS_ENV_PREFIXES = (
    "DYLD_",
    "GIT_CONFIG_",
)
_DANGEROUS_ENV_NAMES = {
    "BASH_ENV", "ENV", "LD_PRELOAD", "PYTHONSTARTUP",
    "GIT_ASKPASS", "SSH_ASKPASS", "SSH_AUTH_SOCK",
    "AWS_SHARED_CREDENTIALS_FILE", "GOOGLE_APPLICATION_CREDENTIALS",
    "NODE_OPTIONS", "PYTHONPATH",
}

_CAPTURE_HEAD_BYTES = 1024
_CAPTURE_TAIL_BYTES = 8 * 1024
_CAPTURE_WINDOW_BYTES = _CAPTURE_HEAD_BYTES + _CAPTURE_TAIL_BYTES


def sanitized_subprocess_env(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper in _DANGEROUS_ENV_NAMES:
            continue
        if any(upper.startswith(prefix) for prefix in _DANGEROUS_ENV_PREFIXES):
            continue
        if _SECRET_ENV_RE.search(upper):
            continue
        result[key] = value
    result["GIT_TERMINAL_PROMPT"] = "0"
    result["GIT_OPTIONAL_LOCKS"] = "0"
    result["PAGER"] = "cat"
    result["GIT_PAGER"] = "cat"
    if extra:
        for key, value in extra.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError("Process environment overrides must be strings")
            upper = key.upper()
            if (
                _SECRET_ENV_RE.search(upper)
                or upper in _DANGEROUS_ENV_NAMES
                or any(upper.startswith(prefix) for prefix in _DANGEROUS_ENV_PREFIXES)
            ):
                raise PermissionError(f"Refusing secret/injection environment variable: {key}")
            result[key] = value
    return result


def sandbox_subprocess_env(plan: SandboxPlan, extra: dict[str, str] | None = None) -> dict[str, str]:
    result = sanitized_subprocess_env(extra)
    if plan.toolchains:
        sanitize_toolchain_environment(result)
    result.update(plan.env_overrides)
    return result


def _trim_head_tail(data: bytes, limit: int) -> bytes:
    """Bound bytes while preserving both diagnostic prefix and final summary."""
    limit = max(0, int(limit))
    if len(data) <= limit:
        return data
    if limit <= 0:
        return b""

    marker = f"\n[KITT capture omitted {len(data) - limit} byte(s)]\n".encode("utf-8")
    if len(marker) >= limit:
        return data[-limit:]

    # Keep more tail than head: test/build summaries and terminal exceptions
    # are disproportionately likely to be at the end of the stream.
    payload = limit - len(marker)
    head_keep = payload // 4
    tail_keep = payload - head_keep
    return data[:head_keep] + marker + data[-tail_keep:]


def _fair_stream_budget(stdout: bytes, stderr: bytes, limit: int) -> tuple[bytes, bytes, bool]:
    """Apply one combined cap without allowing stdout to starve stderr."""
    limit = max(0, int(limit))
    total = len(stdout) + len(stderr)
    if total <= limit:
        return stdout, stderr, False
    if not stdout:
        return b"", _trim_head_tail(stderr, limit), True
    if not stderr:
        return _trim_head_tail(stdout, limit), b"", True

    half = limit // 2
    out_budget = min(len(stdout), half)
    err_budget = min(len(stderr), half)
    remaining = limit - out_budget - err_budget

    # Prefer stderr for leftover capacity because diagnostics commonly live
    # there; give any remainder back to stdout.
    extra_err = min(max(0, len(stderr) - err_budget), remaining)
    err_budget += extra_err
    remaining -= extra_err
    out_budget += min(max(0, len(stdout) - out_budget), remaining)

    return (
        _trim_head_tail(stdout, out_budget),
        _trim_head_tail(stderr, err_budget),
        True,
    )


class _HeadTailCapture:
    """Bounded stream capture retaining both the beginning and the latest bytes."""

    def __init__(self, limit: int, window_bytes: int = _CAPTURE_WINDOW_BYTES):
        requested = max(1024, int(limit))
        self.limit = min(requested, max(1024, min(int(window_bytes), 512 * 1024)))
        self.head_limit = min(_CAPTURE_HEAD_BYTES, self.limit // 4)
        self.tail_limit = self.limit - self.head_limit
        self.head = bytearray()
        self.tail = bytearray()
        self.truncated = False
        self.total_bytes = 0
        self._lock = threading.Lock()

    def consume(self, pipe):
        try:
            while True:
                chunk = pipe.read(64 * 1024)
                if not chunk:
                    break
                with self._lock:
                    self.total_bytes += len(chunk)
                    offset = 0

                    if len(self.head) < self.head_limit:
                        take = min(self.head_limit - len(self.head), len(chunk))
                        self.head.extend(chunk[:take])
                        offset = take

                    if offset < len(chunk) and self.tail_limit > 0:
                        remaining = chunk[offset:]
                        if len(remaining) >= self.tail_limit:
                            # Fast path for verbose commands: never grow the tail
                            # buffer far beyond its retention window just to trim it.
                            self.tail[:] = remaining[-self.tail_limit:]
                        else:
                            self.tail.extend(remaining)
                            overflow = len(self.tail) - self.tail_limit
                            if overflow > 0:
                                del self.tail[:overflow]

                    if self.total_bytes > self.limit:
                        self.truncated = True
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def render(self) -> bytes:
        with self._lock:
            if not self.truncated:
                return bytes(self.head + self.tail)
            omitted = max(0, self.total_bytes - len(self.head) - len(self.tail))
            marker = f"\n[KITT capture omitted {omitted} byte(s)]\n".encode("utf-8")
            tail_budget = max(0, self.tail_limit - len(marker))
            tail = bytes(self.tail[-tail_budget:]) if tail_budget else b""
            return bytes(self.head) + marker + tail


class ProcessRunner:
    def __init__(
        self,
        root_dir: str,
        max_output_bytes: int = 262144,
        sandbox: ExecutionSandbox | None = None,
        *,
        capture_window_bytes: int = _CAPTURE_WINDOW_BYTES,
    ):
        self.root = Path(root_dir).resolve()
        self.max_output_bytes = max(4096, int(max_output_bytes))
        self.capture_window_bytes = max(1024, min(int(capture_window_bytes), 512 * 1024))
        self.sandbox = sandbox or ExecutionSandbox(self.root)

    def _resolve_cwd(self, cwd: str | Path | None) -> Path:
        if cwd is None or not str(cwd).strip() or str(cwd).strip() == ".":
            return self.root

        requested = Path(str(cwd).strip())
        candidate = requested if requested.is_absolute() else self.root / requested
        candidate = candidate.resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise PermissionError("Process cwd must stay inside the workspace") from exc
        if not candidate.exists():
            raise FileNotFoundError(f"Process cwd does not exist: {cwd}")
        if not candidate.is_dir():
            raise NotADirectoryError(f"Process cwd is not a directory: {cwd}")
        return candidate

    def validate_cwd(self, cwd: str | Path | None) -> Path:
        """Validate process cwd before policy/approval so invalid requests never need consent."""
        return self._resolve_cwd(cwd)

    @staticmethod
    def _terminate_tree(proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        if os.name != "nt":
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=1.0)
                return
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass
        else:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=sanitized_subprocess_env(),
                    timeout=3,
                    check=False,
                )
            except Exception:
                pass
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass

    def run(
        self,
        argv: List[str],
        timeout_seconds: int = 120,
        cancellation: Optional[CancellationToken] = None,
        env: Optional[dict[str, str]] = None,
        cwd: str | Path | None = None,
        sandbox_profile: SandboxProfile | None = None,
        require_strong_sandbox: bool = False,
        autonomous_git_write: bool = False,
        prefer_docker_toolchain: bool = False,
        preinstalled_toolchain_only: bool = False,
        ephemeral_maven_settings: bool = False,
    ) -> ProcessResult:
        if (not argv or not isinstance(argv[0], str) or not argv[0]
                or not all(isinstance(x, str) and "\x00" not in x for x in argv)):
            raise ValueError("argv requires a non-empty executable and string arguments without NUL bytes")
        if cancellation is not None:
            cancellation.raise_if_cancelled()
        timeout_seconds = max(1, min(int(timeout_seconds), 3600))
        started = time.monotonic()
        resolved_cwd = self._resolve_cwd(cwd)
        plan = self.sandbox.plan(
            argv,
            resolved_cwd,
            profile=sandbox_profile or "full-access",
            require_strong=require_strong_sandbox,
            autonomous_git_write=autonomous_git_write,
            prefer_docker_toolchain=prefer_docker_toolchain,
            preinstalled_toolchain_only=preinstalled_toolchain_only,
            **({"ephemeral_maven_settings": True} if ephemeral_maven_settings else {}),
            timeout_seconds=timeout_seconds,
        )

        out_cap = _HeadTailCapture(self.max_output_bytes, self.capture_window_bytes)
        err_cap = _HeadTailCapture(self.max_output_bytes, self.capture_window_bytes)
        process_env = sandbox_subprocess_env(plan, env)
        kwargs = dict(
            cwd=plan.host_cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
            shell=False,
            close_fds=True,
            restore_signals=True,
            env=process_env,
        )
        if os.name != "nt":
            kwargs["start_new_session"] = True
        else:
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

        proc = None
        out_thread = None
        err_thread = None
        timed_out = False
        cancelled = False
        try:
            if cancellation is not None:
                cancellation.raise_if_cancelled()
            proc = subprocess.Popen(plan.argv, **kwargs)
            out_thread = threading.Thread(
                target=out_cap.consume, args=(proc.stdout,), daemon=True
            )
            err_thread = threading.Thread(
                target=err_cap.consume, args=(proc.stderr,), daemon=True
            )
            out_thread.start()
            err_thread.start()

            while proc.poll() is None:
                if cancellation and cancellation.cancelled:
                    cancelled = True
                    self._terminate_tree(proc)
                    break
                if time.monotonic() - started > timeout_seconds:
                    timed_out = True
                    self._terminate_tree(proc)
                    break
                time.sleep(0.02)
            if proc.poll() is None:
                self._terminate_tree(proc)
            else:
                proc.wait()
        finally:
            if out_thread is not None:
                out_thread.join(timeout=2.0)
            if err_thread is not None:
                err_thread.join(timeout=2.0)
            if (
                proc is not None
                and (
                    (out_thread is not None and out_thread.is_alive())
                    or (err_thread is not None and err_thread.is_alive())
                )
            ):
                self._terminate_tree(proc)
            self.sandbox.cleanup(plan)

        raw_out = out_cap.render()
        raw_err = err_cap.render()
        out, err, combined_trimmed = _fair_stream_budget(
            raw_out, raw_err, self.max_output_bytes
        )
        combined_truncated = out_cap.truncated or err_cap.truncated or combined_trimmed

        return ProcessResult(
            list(argv),
            proc.returncode if proc is not None and proc.returncode is not None else -1,
            out.decode("utf-8", "replace"),
            err.decode("utf-8", "replace"),
            (time.monotonic() - started) * 1000,
            timed_out,
            cancelled,
            combined_truncated,
            out_cap.total_bytes,
            err_cap.total_bytes,
            sandbox_profile=plan.profile,
            sandbox_backend=plan.backend,
            sandbox_strong=plan.strong,
            sandbox_network_isolated=plan.network_isolated,
            sandbox_reason=plan.reason,
        )
