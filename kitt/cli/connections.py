"""Local, machine-readable connection diagnostics; no automatic login or inference."""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from kitt.domain.entities import ModelProfile
from kitt.llm.catalog import BUILTIN_PROVIDERS
from kitt.llm.external_policy import EXTERNAL_CONNECTIONS, DELEGATION_CONNECTIONS
from kitt.llm.providers.acp_agent import ACP_PROVIDERS


def _descriptors():
    return {p.id: p for p in BUILTIN_PROVIDERS if p.id in EXTERNAL_CONNECTIONS}


def inventory():
    enabled = {x.strip() for x in os.environ.get("KITT_EXTERNAL_AGENT_DELEGATION", "").split(",")}
    rows = []
    for pid, provider in sorted(_descriptors().items()):
        delegation = pid in DELEGATION_CONNECTIONS
        executable = None
        if pid == "custom-acp":
            path = os.environ.get("KITT_CUSTOM_ACP_EXECUTABLE", "")
            executable = bool(os.path.isabs(path) and os.path.isfile(path) and os.access(path, os.X_OK)
                              and (os.name != "nt" or Path(path).suffix.lower() == ".exe"))
        elif delegation:
            binary = "codex" if pid.startswith("codex-") else ACP_PROVIDERS[pid][0]
            path = shutil.which(binary)
            executable = bool(path and (os.name != "nt" or Path(path).suffix.lower() == ".exe"))
        rows.append({
            "id": pid, "name": provider.name, "protocol": provider.protocol,
            "mode": "delegation" if delegation else "inference",
            "processing": "remote", "enabled": not delegation or pid in enabled,
            "executable_present": executable, "model_discovery": provider.supports_model_discovery,
            "host_tools": pid == "chatgpt-plan", "authentication": "unverified",
        })
    return {"schema_version": 1, "connections": rows}


def _emit(value):
    print(json.dumps(value, ensure_ascii=False))
    return 0


def _error(code):
    _emit({"schema_version": 1, "ok": False, "error": code})
    return 2


def run_connections(args):
    action = args.connection_action
    if action == "list":
        return _emit(inventory())
    pid = args.provider
    provider = _descriptors().get(pid)
    if provider is None:
        return _error("UNKNOWN_PROVIDER")
    if action in {"login", "logout"}:
        if pid != "chatgpt-plan":
            return _error("USE_VENDOR_LOGIN")
        from kitt.llm.chatgpt_plan_auth import sign_in, _store
        try:
            if action == "login":
                sign_in()
            else:
                _store().remove_credential("account")
        except Exception:
            return _error("AUTH_ACTION_FAILED")
        return _emit({"schema_version": 1, "ok": True, "provider": pid,
                      "action": action, "remote_revocation": False if action == "logout" else None})
    timeout = args.timeout
    if not 1 <= timeout <= 120:
        return _error("INVALID_TIMEOUT")
    if action == "verify" and not args.confirm_usage:
        return _error("CONFIRM_USAGE_REQUIRED")
    from kitt.llm.registry import ProviderRegistry
    registry = ProviderRegistry()
    try:
        if action == "models":
            result = registry.discover_runtime_models(pid, timeout=timeout)
            return _emit({"schema_version": 1, "provider": pid, "status": result.status.value,
                          "models": [{"id": m.id, "name": m.name,
                                      "supports_tools": m.supports_tools,
                                      "context_window": m.context_window}
                                     for m in result.models[:4096]]})
        if action == "status":
            result = registry.health(pid, timeout=timeout)
            return _emit({"schema_version": 1, "provider": pid, "status": result.status,
                          "authenticated": result.authenticated, "models_available": result.models_available,
                          "error_code": result.error_code, "inference_verified": False})
        if action != "verify":
            return _error("UNKNOWN_ACTION")
        # Only a deliberately requested fixed, non-sensitive synthetic prompt.
        # No workspace, model output, credentials or upstream error body is emitted.
        if not isinstance(args.model, str) or not args.model.strip() or len(args.model) > 512:
            return _error("INVALID_MODEL")
        from kitt.llm.client import LLMClient
        profile = ModelProfile(backend=pid, protocol=pid, model=args.model,
                               base_url=provider.base_url, supports_tools=False,
                               supports_json=False, request_timeout_seconds=timeout,
                               enforce_local_limits=False, max_output_tokens=32)
        start = time.monotonic()
        with LLMClient(profile, registry=registry) as client:
            reply = client.chat([{"role": "user", "content": "Reply with exactly KITT_OK and nothing else."}])
        verified = reply.strip() == "KITT_OK"
        _emit({"schema_version": 1, "provider": pid, "ok": verified,
               "inference_verified": verified, "elapsed_ms": round((time.monotonic()-start)*1000),
               "error": None if verified else "UNEXPECTED_REPLY"})
        return 0 if verified else 2
    except Exception:
        return _error("CONNECTION_FAILED")
