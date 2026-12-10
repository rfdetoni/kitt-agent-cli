"""Read-only Control Center overlay storage adapter."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Iterable

_SCHEMA_VERSION = 1
_MAX_BYTES = 2 * 1024 * 1024


def config_root() -> Path:
    if os.name == "nt":
        base = Path(os.getenv("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.getenv("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "kitt"


def overlay_path() -> Path:
    explicit = os.getenv("KITT_CONTROL_CENTER_CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    return config_root() / "control-center" / "overrides.json"


def load_overlay(path: Path | None = None) -> dict[str, Any]:
    target = path or overlay_path()
    try:
        stat = target.stat()
    except FileNotFoundError:
        return {"schema_version": _SCHEMA_VERSION, "revision": 0, "components": {}}
    except OSError:
        return {"schema_version": _SCHEMA_VERSION, "revision": 0, "components": {}}
    if stat.st_size > _MAX_BYTES:
        raise ValueError("KITT Control Center overlay exceeds 2 MiB")
    raw = target.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("schema_version") != _SCHEMA_VERSION:
        raise ValueError("Unsupported KITT Control Center overlay schema")
    components = data.get("components")
    if not isinstance(components, dict):
        raise ValueError("KITT Control Center overlay components must be an object")
    return data


def section(section_id: str, *, overlay: dict[str, Any] | None = None) -> dict[str, Any]:
    data = overlay if overlay is not None else load_overlay()
    value = data.get("components", {}).get(section_id, {})
    return dict(value) if isinstance(value, dict) else {}


def merged_sections(section_ids: Iterable[str]) -> dict[str, Any]:
    data = load_overlay()
    result: dict[str, Any] = {}
    for section_id in section_ids:
        result.update(section(section_id, overlay=data))
    return result


def runtime_overrides(allowed_fields: set[str]) -> dict[str, Any]:
    """Return Agent RuntimeConfig-compatible overrides only.

    Unknown keys are ignored here because the Control Center backend is the
    validation authority; keeping a local allowlist protects older Agent builds
    from newer catalogs.
    """
    values = merged_sections(("agent.runtime", "agent.context", "agent.security"))
    return {key: value for key, value in values.items() if key in allowed_fields}
