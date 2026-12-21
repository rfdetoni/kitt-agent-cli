"""Present external-file write approval without granting wider authority."""
from __future__ import annotations

from kitt.security.workspace_scope import EXTERNAL_WRITE


def is_external_write(tool_name: object) -> bool:
    return tool_name == EXTERNAL_WRITE


def external_write_path(args: object) -> str:
    path = args.get("path") if isinstance(args, dict) else None
    if not isinstance(path, str) or not path:
        return "(unknown path)"
    return repr(path)
