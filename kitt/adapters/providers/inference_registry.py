"""Persistent user-local registry for KITT Inference servers."""
from __future__ import annotations

import json
import os
import stat
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from kitt.adapters.providers.endpoint_security import (
    ProviderEndpointTrustStore,
    _CredentialFileLock,
    inference_credential_ref,
    inference_endpoint_origin,
)
from kitt.adapters.providers.http_security import close_pooled_connections
from kitt.security.credentials import atomic_write_secure
from kitt.security.private_state import kitt_home

_REGISTRY_VERSION = 1
_MAX_REGISTRY_BYTES = 262_144


def _clean_str_list(values: Any) -> List[str]:
    if not isinstance(values, (list, tuple)):
        return []
    out: List[str] = []
    for item in values:
        if isinstance(item, str) and item.strip() and item.strip() not in out:
            out.append(item.strip())
    return out


class InferenceRegistry:
    """Atomic, lock-protected configuration store for KITT Inference endpoints."""

    def __init__(self, path: Optional[Path] = None, trust_store: Optional[ProviderEndpointTrustStore] = None):
        self.path = Path(path or (kitt_home() / "inference-servers.json"))
        self.trust_store = trust_store or ProviderEndpointTrustStore()
        self._lock = threading.RLock()
        self._file_lock_path = self.path.with_suffix(".lock")

    def _default_state(self) -> Dict[str, Any]:
        return {
            "version": _REGISTRY_VERSION,
            "selected_server": None,
            "selected_model": None,
            "auto_select": False,
            "servers": {},
        }

    def _ensure_private_parent(self) -> None:
        parent = self.path.parent
        if parent.is_symlink():
            raise ValueError(f"Inference registry parent must not be a symlink: {parent}")
        parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass

    def _read_unlocked(self) -> Dict[str, Any]:
        if not self.path.exists():
            return self._default_state()
        if self.path.is_symlink():
            raise ValueError(f"Refusing symlink inference registry file: {self.path}")
        st = self.path.stat()
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Inference registry must be a regular file: {self.path}")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise ValueError(f"Inference registry owner mismatch: {self.path}")
        if stat.S_IMODE(st.st_mode) & 0o077 != 0:
            raise ValueError(f"Inference registry permissions must be 0600: {self.path}")
        raw = self.path.read_bytes()
        if len(raw) > _MAX_REGISTRY_BYTES:
            raise ValueError("Inference registry state exceeds size limit")
        if not raw.strip():
            return self._default_state()
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return self._default_state()
        servers = data.get("servers")
        if not isinstance(servers, dict):
            servers = {}
        return {
            "version": _REGISTRY_VERSION,
            "selected_server": data.get("selected_server") if isinstance(data.get("selected_server"), str) else None,
            "selected_model": data.get("selected_model") if isinstance(data.get("selected_model"), str) else None,
            "auto_select": bool(data.get("auto_select", False)),
            "servers": dict(servers),
        }

    def _write_unlocked(self, state: Dict[str, Any]) -> None:
        payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
        if len(payload.encode("utf-8")) > _MAX_REGISTRY_BYTES:
            raise ValueError("Inference registry state exceeds size limit")
        self._ensure_private_parent()
        atomic_write_secure(self.path, payload)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock, _CredentialFileLock(self._file_lock_path):
            return self._read_unlocked()

    def list_servers(self) -> List[Dict[str, Any]]:
        state = self.snapshot()
        items = list(state["servers"].values())
        items.sort(key=lambda item: (int(item.get("priority", 100)), str(item.get("name", ""))))
        return items

    def get_server(self, name: str) -> Optional[Dict[str, Any]]:
        key = (name or "").strip()
        if not key:
            return None
        state = self.snapshot()
        entry = state["servers"].get(key)
        return dict(entry) if isinstance(entry, dict) else None

    def find_by_origin(self, origin: str) -> Optional[Dict[str, Any]]:
        norm = inference_endpoint_origin(origin)
        for entry in self.list_servers():
            if entry.get("origin") == norm:
                return entry
        return None

    def add_server(
        self,
        *,
        name: str,
        url: str,
        ca_file: Optional[str] = None,
        credential_ref: Optional[str] = None,
        server_id: Optional[str] = None,
        auto_allowed: bool = True,
        allowed_models: Optional[List[str]] = None,
        allowed_workspaces: Optional[List[str]] = None,
        priority: int = 100,
        limits: Optional[Dict[str, Any]] = None,
        enabled: bool = True,
        trust_origin: bool = True,
    ) -> Dict[str, Any]:
        alias = (name or "").strip()
        if not alias:
            raise ValueError("Server name/alias is required")
        origin = inference_endpoint_origin(url)
        expected_ref = inference_credential_ref(origin)
        if credential_ref and credential_ref.strip() and credential_ref.strip() != expected_ref:
            # Allow a user-supplied label only via alias/metadata while enforcing origin-bound ref
            # unless caller explicitly wants origin-scoped ref.
            raise ValueError(
                f"KITT Inference credential_ref must be origin-bound ({expected_ref}); "
                f"got {credential_ref!r}"
            )
        resolved_ca: Optional[str] = None
        if ca_file:
            ca_path = Path(str(ca_file)).expanduser().resolve()
            if not ca_path.is_file():
                raise ValueError(f"CA file does not exist: {ca_file}")
            resolved_ca = str(ca_path)

        if trust_origin:
            self.trust_store.trust("kitt-inference", origin)

        with self._lock, _CredentialFileLock(self._file_lock_path):
            state = self._read_unlocked()
            existing = state["servers"].get(alias)
            if isinstance(existing, dict) and existing.get("origin") and existing.get("origin") != origin:
                # Re-onboarding on origin change invalidates prior identity unless caller supplies new server_id.
                if server_id is None:
                    server_id = None
            record: Dict[str, Any] = {
                "name": alias,
                "origin": origin,
                "server_id": server_id.strip() if isinstance(server_id, str) and server_id.strip() else None,
                "credential_ref": expected_ref if origin.startswith("https://") or credential_ref else None,
                "ca_file": resolved_ca,
                "auto_allowed": bool(auto_allowed),
                "allowed_models": _clean_str_list(allowed_models),
                "allowed_workspaces": _clean_str_list(allowed_workspaces),
                "priority": int(priority),
                "limits": dict(limits) if isinstance(limits, dict) else {},
                "enabled": bool(enabled),
            }
            state["servers"][alias] = record
            self._write_unlocked(state)
            return dict(record)

    def update_server_identity(self, name: str, *, server_id: str) -> Optional[Dict[str, Any]]:
        alias = (name or "").strip()
        with self._lock, _CredentialFileLock(self._file_lock_path):
            state = self._read_unlocked()
            entry = state["servers"].get(alias)
            if not isinstance(entry, dict):
                return None
            entry["server_id"] = server_id.strip()
            state["servers"][alias] = entry
            self._write_unlocked(state)
            return dict(entry)

    def set_enabled(self, name: str, enabled: bool) -> Optional[Dict[str, Any]]:
        alias = (name or "").strip()
        with self._lock, _CredentialFileLock(self._file_lock_path):
            state = self._read_unlocked()
            entry = state["servers"].get(alias)
            if not isinstance(entry, dict):
                return None
            entry["enabled"] = bool(enabled)
            state["servers"][alias] = entry
            self._write_unlocked(state)
            return dict(entry)

    def set_selection(
        self,
        *,
        server_name: Optional[str] = None,
        model: Optional[str] = None,
        auto_select: Optional[bool] = None,
    ) -> Dict[str, Any]:
        with self._lock, _CredentialFileLock(self._file_lock_path):
            state = self._read_unlocked()
            if server_name is not None:
                alias = server_name.strip()
                if alias and alias not in state["servers"]:
                    raise ValueError(f"Unknown KITT Inference server {alias!r}")
                state["selected_server"] = alias or None
            if model is not None:
                state["selected_model"] = model.strip() or None
            if auto_select is not None:
                state["auto_select"] = bool(auto_select)
                if auto_select:
                    state["selected_server"] = state.get("selected_server")
            self._write_unlocked(state)
            return dict(state)

    def remove_server(self, name: str, *, untrust_if_unused: bool = True) -> Optional[Dict[str, Any]]:
        alias = (name or "").strip()
        with self._lock, _CredentialFileLock(self._file_lock_path):
            state = self._read_unlocked()
            removed = state["servers"].pop(alias, None)
            if not isinstance(removed, dict):
                return None
            if state.get("selected_server") == alias:
                state["selected_server"] = None
            still_used = any(
                isinstance(item, dict) and item.get("origin") == removed.get("origin")
                for item in state["servers"].values()
            )
            self._write_unlocked(state)

        origin = str(removed.get("origin") or "")
        if origin:
            if untrust_if_unused and not still_used:
                self.trust_store.untrust("kitt-inference", origin)
            try:
                from urllib.parse import urlsplit

                close_pooled_connections(urlsplit(origin).netloc)
            except Exception:
                pass
        return dict(removed)
