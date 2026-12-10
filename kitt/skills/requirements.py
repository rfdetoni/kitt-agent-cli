"""Bounded, fail-closed environment gating for skill discovery.

The frontmatter field uses JSON, e.g.
requires: {"bins": ["git"], "env": ["PROJECT_ID"], "config": ["enabled"]}
Only presence is tested; environment values never enter descriptors or prompts.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Mapping
from typing import Any


def requirements_met(content: str, config: Mapping[str, Any] | None = None) -> bool:
    front = re.match(r"^---\s*\n(.*?)\n---", content, re.S)
    if not front:
        return True
    field = re.search(r"(?m)^requires\s*:(.*)$", front.group(1))
    if not field:
        return True
    try:
        requirements = json.loads(field.group(1).strip())
    except (ValueError, TypeError):
        return False
    if not isinstance(requirements, dict) or set(requirements) - {"bins", "env", "config"}:
        return False
    for kind, values in requirements.items():
        if (not isinstance(values, list) or len(values) > 32
            or any(not isinstance(value, str) or not value or len(value) > 256 for value in values)):
            return False
        if kind == "bins" and any(shutil.which(value) is None for value in values):
            return False
        if kind == "env" and any(not os.environ.get(value) for value in values):
            return False
        if kind == "config" and any(not (config or {}).get(value) for value in values):
            return False
    return True
