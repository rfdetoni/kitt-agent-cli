"""Opt-in ACP delegation to installed agents, not raw model inference."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager

from kitt.llm.domain import (
    ModelDescriptor, ModelDiscoveryResult, ProviderAuthError, ProviderCapabilityError,
    ProviderDiscoveryStatus, ProviderHealth, ProviderProtocolError,
)
from kitt.llm.http_security import _ACTIVE_CANCELLATION

ACP_PROVIDERS = {
    "antigravity-acp": ("agy", "acp"),
    "gemini-cli-acp": ("gemini", "--acp"),
    "copilot-acp": ("copilot", "--acp"),
    "custom-acp": (),
}
_MAX_FRAME = 1024 * 1024
_MAX_TOTAL = 8 * 1024 * 1024
_SLOTS = threading.BoundedSemaphore(2)


def _command(provider_id):
    enabled = os.environ.get("KITT_EXTERNAL_AGENT_DELEGATION", "").split(",")
    if provider_id not in {item.strip() for item in enabled}:
        raise ProviderAuthError("ACP delegation requires explicit operator authorization")
    if provider_id == "custom-acp":
        path = os.environ.get("KITT_CUSTOM_ACP_EXECUTABLE", "")
        if not os.path.isabs(path) or not os.path.isfile(path) or not os.access(path, os.X_OK):
            raise ProviderAuthError("Configure an absolute executable path locally for custom ACP")
        try:
            args = json.loads(os.environ.get("KITT_CUSTOM_ACP_ARGS", "[]"))
        except ValueError:
            raise ProviderAuthError("Invalid custom ACP argument array") from None
        if (not isinstance(args, list) or len(args) > 32
                or any(not isinstance(arg, str) or len(arg) > 4096 or "\0" in arg for arg in args)):
            raise ProviderAuthError("Invalid custom ACP argument array")
    else:
        binary, *args = ACP_PROVIDERS[provider_id]
        path = shutil.which(binary)
    if not path:
        raise ProviderAuthError("Install and authenticate the selected ACP agent")
    if os.name == "nt" and Path(path).suffix.lower() != ".exe":
        raise ProviderAuthError("ACP on Windows requires a native executable")
    return [os.path.abspath(path), *args]


def _check(base_url, api_key):
    if base_url not in (None, "", "http://127.0.0.1") or api_key:
        raise ProviderAuthError("ACP uses the installed agent's own local account")


def _environment():
    allowed = {"PATH", "HOME", "USER", "LOGNAME", "USERPROFILE", "APPDATA",
               "LOCALAPPDATA", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR",
               "LANG", "LC_ALL", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
               "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"}
    return {key: value for key, value in os.environ.items() if key.upper() in allowed}


class _Connection:
    def __init__(self, command, cwd, timeout, *, rpc_version=True):
        self.rpc_version = rpc_version
        self.cwd = cwd
        self.deadline = time.monotonic() + max(1, timeout)
        self.cancel = _ACTIVE_CANCELLATION.get()
        self.messages = queue.Queue(maxsize=8)
        self.stop = threading.Event()
        self.sequence = 0
        self.seen_bytes = 0
        self.process = subprocess.Popen(command, cwd=cwd, env=_environment(),
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.writer = None

    def _read(self):
        try:
            while not self.stop.is_set():
                frame = self.process.stdout.readline(_MAX_FRAME + 1)
                if not frame or len(frame) > _MAX_FRAME or not frame.endswith(b"\n"):
                    break
                while not self.stop.is_set():
                    try:
                        self.messages.put(frame, timeout=0.1)
                        break
                    except queue.Full:
                        continue
        except OSError:
            pass
        finally:
            self.stop.set()

    def _send(self, data):
        if not self.rpc_version:
            data = {key: value for key, value in data.items() if key != "jsonrpc"}
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
        if len(raw) > _MAX_FRAME:
            raise ProviderCapabilityError("ACP frame exceeds limit")
        done = threading.Event()
        failed = []
        def write_frame():
            try:
                self.process.stdin.write(raw)
                self.process.stdin.flush()
            except (OSError, ValueError):
                failed.append(True)
            finally:
                done.set()
        self.writer = threading.Thread(target=write_frame, daemon=True)
        self.writer.start()
        while not done.wait(0.05):
            if self.cancel:
                self.cancel.check()
            if time.monotonic() >= self.deadline:
                raise ProviderProtocolError("ACP write deadline exceeded; not replayed")
        if failed:
            raise ProviderProtocolError("ACP write failed; not replayed")

    def _next(self):
        while True:
            if self.cancel:
                self.cancel.check()
            if time.monotonic() >= self.deadline:
                raise ProviderProtocolError("ACP deadline exceeded; not replayed")
            try:
                raw = self.messages.get(timeout=0.1)
            except queue.Empty:
                if self.stop.is_set():
                    raise ProviderProtocolError("ACP stream ended before completion") from None
                continue
            self.seen_bytes += len(raw)
            if self.seen_bytes > _MAX_TOTAL:
                raise ProviderProtocolError("ACP response exceeds limit")
            try:
                event = json.loads(raw)
            except (ValueError, UnicodeError):
                raise ProviderProtocolError("Invalid ACP event") from None
            if not isinstance(event, dict) or (self.rpc_version and event.get("jsonrpc") != "2.0"):
                raise ProviderProtocolError("Invalid ACP frame")
            return event

    def call(self, method, params, on_update=None):
        self.sequence += 1
        request_id = self.sequence
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            event = self._next()
            if "method" in event:
                if "id" in event:
                    if event["method"] == "session/request_permission":
                        reply = {"result": {"outcome": {"outcome": "cancelled"}}}
                    else:
                        reply = {"error": {"code": -32601, "message": "Client action denied"}}
                    self._send({"jsonrpc": "2.0", "id": event["id"], **reply})
                elif event["method"] == "session/update" and on_update:
                    yield from on_update(event.get("params"))
                continue
            if event.get("id") != request_id:
                raise ProviderProtocolError("Unexpected ACP response identity")
            if "error" in event:
                error = event["error"]
                if isinstance(error, dict) and error.get("code") == -32000:
                    raise ProviderAuthError("ACP session unavailable; verify the local login")
                raise ProviderProtocolError("ACP request failed; not replayed")
            result = event.get("result")
            if not isinstance(result, dict):
                raise ProviderProtocolError("Invalid ACP result")
            return result

    def initialize(self):
        result = yield from self.call("initialize", {
            "protocolVersion": 1, "clientCapabilities": {},
            "clientInfo": {"name": "kitt", "version": "1"},
        })
        if result.get("protocolVersion") != 1:
            raise ProviderProtocolError("Unsupported ACP version")
        return (yield from self.call("session/new", {"cwd": self.cwd, "mcpServers": []}))

    def close(self):
        self.stop.set()
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=5)
        if self.writer is not None:
            self.writer.join(timeout=1)
        if self.writer is None or not self.writer.is_alive():
            self.process.stdin.close()
        self.reader.join(timeout=1)
        if not self.reader.is_alive():
            self.process.stdout.close()


@contextmanager
def _open(provider_id, timeout):
    with _open_command(_command(provider_id), timeout) as conn:
        yield conn


@contextmanager
def _open_command(command, timeout, *, rpc_version=True):
    if not _SLOTS.acquire(blocking=False):
        raise ProviderProtocolError("ACP delegation capacity reached")
    try:
        with tempfile.TemporaryDirectory(prefix="kitt-acp-") as cwd:
            conn = _Connection(command, cwd, timeout, rpc_version=rpc_version)
            try:
                yield conn
            finally:
                conn.close()
    except (OSError, subprocess.TimeoutExpired):
        raise ProviderProtocolError("ACP process failed; not replayed") from None
    finally:
        _SLOTS.release()


def _consume(generator):
    try:
        while True:
            next(generator)
    except StopIteration as finished:
        return finished.value


def _models(session):
    state = session.get("models")
    rows = state.get("availableModels", []) if isinstance(state, dict) else []
    if not isinstance(rows, list):
        return []
    return [row for row in rows[:512] if isinstance(row, dict)
            and isinstance(row.get("modelId"), str) and 0 < len(row["modelId"]) <= 512]


def _update(session_id, params):
    if not isinstance(params, dict) or params.get("sessionId") != session_id:
        raise ProviderProtocolError("Unexpected ACP session update")
    update = params.get("update")
    if not isinstance(update, dict):
        raise ProviderProtocolError("Invalid ACP update")
    kind = update.get("sessionUpdate")
    if kind == "agent_message_chunk":
        content = update.get("content")
        if isinstance(content, dict) and content.get("type") == "text" and isinstance(content.get("text"), str):
            if content["text"]:
                yield content["text"]
        else:
            raise ProviderCapabilityError("ACP returned non-text content")
    elif kind in {"tool_call", "tool_call_update"}:
        raise ProviderProtocolError("External agent attempted a tool action; result rejected")


class ACPAgentAdapter:
    def __init__(self, provider_id):
        if provider_id not in ACP_PROVIDERS:
            raise ValueError("Unknown ACP agent")
        self.provider_id = provider_id

    def stream(self, request):
        _check(request.base_url, request.api_key)
        if request.tool_definitions or request.response_format or request.context_envelope:
            raise ProviderCapabilityError("ACP delegation supports plain text only")
        messages = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})
        for msg in request.messages:
            if (not isinstance(msg, dict) or msg.get("role") not in {"system", "developer", "user", "assistant"}
                    or not isinstance(msg.get("content"), str) or msg.get("tool_calls")):
                raise ProviderCapabilityError("Unsupported ACP message")
            messages.append({"role": msg["role"], "content": msg["content"]})
        prompt = "Answer the final user request as text only; do not use tools.\n" + json.dumps(messages, ensure_ascii=False)
        if len(prompt.encode()) > 128 * 1024:
            raise ProviderCapabilityError("ACP prompt exceeds limit")
        with _open(self.provider_id, request.timeout_seconds) as conn:
            session = yield from conn.initialize()
            session_id = session.get("sessionId")
            if not isinstance(session_id, str) or not session_id:
                raise ProviderProtocolError("ACP session ID missing")
            if request.model != "default":
                if request.model not in {row["modelId"] for row in _models(session)}:
                    raise ProviderCapabilityError("Selected model not advertised by ACP session")
                yield from conn.call("session/set_model", {"sessionId": session_id, "modelId": request.model})
            result = yield from conn.call("session/prompt", {
                "sessionId": session_id, "prompt": [{"type": "text", "text": prompt}],
            }, lambda params: _update(session_id, params))
            if result.get("stopReason") != "end_turn":
                raise ProviderProtocolError("ACP generation did not complete normally")

    def list_models(self, base_url=None, api_key=None, timeout=5.0):
        try:
            _check(base_url, api_key)
            with _open(self.provider_id, timeout) as conn:
                session = _consume(conn.initialize())
            models = [ModelDescriptor(provider_id=self.provider_id, id=row["modelId"],
                      name=row["name"] if isinstance(row.get("name"), str) else row["modelId"],
                      supports_tools=False, supports_temperature=False, context_window=None,
                      max_output_tokens=None) for row in _models(session)]
            return ModelDiscoveryResult(ProviderDiscoveryStatus.SUCCESS if models else ProviderDiscoveryStatus.NO_MODELS, models)
        except ProviderAuthError:
            return ModelDiscoveryResult(ProviderDiscoveryStatus.AUTH_REQUIRED)
        except ProviderProtocolError:
            return ModelDiscoveryResult(ProviderDiscoveryStatus.UNREACHABLE)

    def health(self, base_url=None, api_key=None, timeout=5.0):
        result = self.list_models(base_url, api_key, timeout)
        ok = result.status in {ProviderDiscoveryStatus.SUCCESS, ProviderDiscoveryStatus.NO_MODELS}
        return ProviderHealth(status="degraded" if ok else "unhealthy",
                              authenticated=False if result.status == ProviderDiscoveryStatus.AUTH_REQUIRED else None,
                              models_available=len(result.models) if ok else None,
                              error_code="INFERENCE_UNVERIFIED" if ok else result.status.value)
