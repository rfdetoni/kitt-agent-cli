"""Small, operator-owned capability snapshot for the LLM-first execution prompt.

Observations are advisory, never approvals or capabilities granted to a model.
Only describe the managed RE lab when the operator explicitly mentions it.
Rendered as plain actionable facts: no fingerprint, no host paths, no JSON
the model must decode, and no workflow rules that tool guidance already owns.
"""
from __future__ import annotations

from pathlib import Path
import re
import shutil


def _yes_no(value: bool) -> str:
    return "yes" if value else "no"


def capability_snapshot_for_prompt(prompt: str, workspace: Path) -> str:
    root = Path(workspace)
    text = str(prompt or "").casefold()
    re_task = bool(re.search(
        r"\b(?:re.lab|kitt[ -]re|guest[ -]linux|linux[ -]guest|wine[ -]staging|oracle)\b",
        text,
    ))
    lines = [
        "Host capabilities (advisory observations, not authorization): "
        f"workspace_is_git={_yes_no((root / '.git').exists())}; "
        f"host_git={_yes_no(bool(shutil.which('git')))}; "
        f"host_docker={_yes_no(bool(shutil.which('docker')))}.",
        "Prefer repo.batch_read for up to eight independent read-only lookups; "
        "flow.execute is read-only and cannot contain process.run.",
    ]
    if re_task:
        # Docker is deliberately not probed from the model: the lab topology is
        # operator-configured. Never assume a container is running/attested.
        # Bound the expensive Docker read to one snapshot per relevant turn.
        # These observations remain advisory and are never an execution grant.
        try:
            from kitt import re_docker_lab
            current = re_docker_lab.inspect("linux")
            linux_state = str(current.get("status") or "unknown") if current else "missing"
        except (OSError, ValueError, RuntimeError):
            linux_state = "unknown"
        lines.append(
            "RE lab: linux_container=kitt-re-full; "
            f"linux_status={linux_state}; linux_network=none; "
            "guest_workspace=/workspace; guest_network_clone=no; "
            "guest_git_push=no; "
            "host_network_staging='kitt re lab stage-wine --approve' (operator only); "
            "windows_oracle=fixed hash-pinned probes only, not an interactive shell."
        )
    return "\n".join(lines)
