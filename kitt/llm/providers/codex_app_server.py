"""Codex App Server over documented stdio JSON-RPC, using Codex-managed login."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from kitt.llm.domain import (
    ModelDescriptor, ModelDiscoveryResult, ProviderDiscoveryStatus, ProviderHealth,
    ProviderAuthError, ProviderCapabilityError, ProviderProtocolError,
)
from kitt.llm.providers.acp_agent import _open_command, _consume
from kitt.llm.providers.codex_cli import _check


def _command():
    if "codex-app-server" not in {x.strip() for x in os.environ.get("KITT_EXTERNAL_AGENT_DELEGATION", "").split(",")}:
        raise ProviderAuthError("Codex App Server requires explicit local operator authorization")
    binary = shutil.which("codex")
    if not binary or (os.name == "nt" and Path(binary).suffix.lower() != ".exe"):
        raise ProviderAuthError("Install the native Codex CLI and run codex login")
    return [os.path.abspath(binary), "app-server"]


def _initialize(conn):
    yield from conn.call("initialize", {
        "clientInfo": {"name": "kitt", "title": "KITT", "version": "1"},
    })
    conn._send({"method": "initialized", "params": {}})
    account = yield from conn.call("account/read", {"refreshToken": False})
    identity = account.get("account")
    if not isinstance(identity, dict) or identity.get("type") != "chatgpt":
        raise ProviderAuthError("Sign in to Codex with ChatGPT before connecting")


def _event(conn, thread_id, turn_id, event):
    method = event.get("method")
    if "id" in event:
        # Reject every server-initiated action, including external token
        # refresh, approvals and dynamic tools. Never send credentials.
        conn._send({"id": event["id"], "error": {"code": -32601, "message": "Client action denied"}})
        raise ProviderProtocolError("Codex requested an external action; turn rejected")
    params = event.get("params")
    if not isinstance(params, dict):
        return None
    if method in {"item/agentMessage/delta", "item/started", "item/completed", "turn/completed"}:
        if params.get("threadId") != thread_id or params.get("turnId", turn_id) != turn_id:
            raise ProviderProtocolError("Unexpected Codex event identity")
    if method in {"item/started", "item/completed"}:
        item = params.get("item", {})
        if not isinstance(item, dict) or item.get("type") not in {"agentMessage", "reasoning", "userMessage"}:
            raise ProviderProtocolError("Codex attempted a non-text action; result rejected")
    if method == "item/agentMessage/delta":
        delta = params.get("delta")
        if not isinstance(delta, str):
            raise ProviderProtocolError("Invalid Codex text delta")
        return ("delta", delta)
    if method == "turn/completed":
        turn = params.get("turn", {})
        if not isinstance(turn, dict) or turn.get("id") != turn_id or turn.get("status") != "completed":
            raise ProviderProtocolError("Codex turn not completed")
        return ("done", None)
    if method == "error":
        raise ProviderProtocolError("Codex turn failed; not replayed")
    return None


class CodexAppServerAdapter:
    def stream(self, request):
        _check(request.base_url, request.api_key)
        if request.tool_definitions or request.response_format or request.context_envelope:
            raise ProviderCapabilityError("Codex delegation accepts plain text only")
        messages = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})
        for msg in request.messages:
            if (not isinstance(msg, dict) or msg.get("role") not in {"system", "developer", "user", "assistant"}
                    or not isinstance(msg.get("content"), str) or msg.get("tool_calls")):
                raise ProviderCapabilityError("Unsupported Codex message")
            messages.append({"role": msg["role"], "content": msg["content"]})
        prompt = "Answer the final user message as text only; do not use tools.\n" + json.dumps(messages, ensure_ascii=False)
        if len(prompt.encode()) > 128 * 1024:
            raise ProviderCapabilityError("Codex prompt too large")
        with _open_command(_command(), request.timeout_seconds, rpc_version=False) as conn:
            yield from _initialize(conn)
            params = {"cwd": conn.cwd, "approvalPolicy": "never", "sandbox": "read-only",
                      "ephemeral": True, "config": {"web_search": "disabled"}}
            if request.model != "default":
                params["model"] = request.model
            result = yield from conn.call("thread/start", params)
            thread = result.get("thread", {})
            thread_id = thread.get("id")
            if not isinstance(thread_id, str) or not thread_id or thread.get("ephemeral") is not True:
                raise ProviderProtocolError("Codex did not create a verified ephemeral thread")
            # A turn may emit notifications before its RPC acknowledgement.
            pending = []
            conn.sequence += 1
            rid = conn.sequence
            conn._send({"id": rid, "method": "turn/start", "params": {
                "threadId": thread_id, "input": [{"type": "text", "text": prompt}],
            }})
            while True:
                event = conn._next()
                if "method" in event:
                    if "id" in event:
                        conn._send({"id": event["id"], "error": {"code": -32601, "message": "Client action denied"}})
                        raise ProviderProtocolError("Codex requested a client action")
                    pending.append(event)
                    if len(pending) > 128:
                        raise ProviderProtocolError("Too many Codex events before turn acknowledgement")
                    continue
                if event.get("id") != rid or "error" in event:
                    raise ProviderProtocolError("Codex turn start failed; not replayed")
                turn = event.get("result", {}).get("turn", {})
                turn_id = turn.get("id")
                if not isinstance(turn_id, str) or not turn_id:
                    raise ProviderProtocolError("Codex turn identity missing")
                break
            emitted = False
            while True:
                event = pending.pop(0) if pending else conn._next()
                update = _event(conn, thread_id, turn_id, event)
                if update is None:
                    continue
                kind, text = update
                if kind == "done":
                    if not emitted:
                        raise ProviderProtocolError("Codex completed without text deltas")
                    return
                if text:
                    emitted = True
                    yield text

    def list_models(self, base_url=None, api_key=None, timeout=5.0):
        try:
            _check(base_url, api_key)
            with _open_command(_command(), timeout, rpc_version=False) as conn:
                _consume(_initialize(conn))
                result = _consume(conn.call("model/list", {"limit": 100}))
            rows = result.get("data")
            if not isinstance(rows, list):
                return ModelDiscoveryResult(ProviderDiscoveryStatus.INVALID_RESPONSE)
            models = [ModelDescriptor(provider_id="codex-app-server", id=row["model"],
                      name=row.get("displayName") or row["model"], supports_tools=False,
                      supports_temperature=False, context_window=None, max_output_tokens=None)
                      for row in rows[:100] if isinstance(row, dict)
                      and isinstance(row.get("model"), str) and row["model"] and not row.get("hidden")]
            return ModelDiscoveryResult(ProviderDiscoveryStatus.SUCCESS if models else ProviderDiscoveryStatus.NO_MODELS, models)
        except ProviderAuthError:
            return ModelDiscoveryResult(ProviderDiscoveryStatus.AUTH_REQUIRED)
        except ProviderProtocolError:
            return ModelDiscoveryResult(ProviderDiscoveryStatus.UNREACHABLE)

    def health(self, base_url=None, api_key=None, timeout=5.0):
        result = self.list_models(base_url, api_key, timeout)
        ok = result.status in {ProviderDiscoveryStatus.SUCCESS, ProviderDiscoveryStatus.NO_MODELS}
        return ProviderHealth(status="degraded" if ok else "unhealthy",
                              authenticated=True if ok else False if result.status == ProviderDiscoveryStatus.AUTH_REQUIRED else None,
                              models_available=len(result.models) if ok else None,
                              error_code="INFERENCE_UNVERIFIED" if ok else result.status.value)
