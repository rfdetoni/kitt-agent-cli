from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from kitt.domain.redaction import redact

_ANSI_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)")
_ANSI_STRING_RE = re.compile(r"(?:\x1b[P^_X]|[\x90\x98\x9e\x9f])[^\x1b\x9c]*(?:\x1b\\|\x9c)")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_DIAG_HINTS = (
    "error", "failed", "failure", "exception", "traceback", "caused by:",
    "assertionerror", "conflict", "fatal", "warning[", "error[", "--> ",
    "expected:", "actual:", "diff --git", "@@ ", "e   ",
)


def normalize_terminal_output(raw_output: str, *, max_line_chars: int = 4096) -> str:
    """Strip ANSI/control sequences, normalize CRLF/CR overwrites, and clamp giant lines."""
    text = str(raw_output).encode("utf-8", "replace").decode("utf-8")
    text = _ANSI_OSC_RE.sub("", text)
    text = _ANSI_STRING_RE.sub("", text)
    text = _ANSI_CSI_RE.sub("", text)
    text = text.replace("\r\n", "\n")
    if "\r" in text:
        text = "\n".join(line.rsplit("\r", 1)[-1] for line in text.split("\n"))
    text = _CTRL_RE.sub("", text)
    if max_line_chars > 0 and len(text) > max_line_chars:
        lines = text.splitlines(keepends=True)
        clamped = [
            (ln[:max_line_chars] + "...[line truncated]\n") if len(ln) > max_line_chars else ln
            for ln in lines
        ]
        text = "".join(clamped)
    return text


def extract_compact_diagnostics(text: str, *, max_chars: int) -> str | None:
    """Extract high-signal diagnostic lines (pytest/Cargo/Maven/TS/Git/logs) within max_chars."""
    if max_chars <= 0:
        return None
    lines = text.splitlines()
    if len(lines) <= 4:
        return None
    picked: list[str] = []
    seen: set[str] = set()
    used = 0
    for idx, line in enumerate(lines):
        low = line.lower()
        if any(hint in low for hint in _DIAG_HINTS):
            stripped = line.strip()
            if not stripped or stripped in seen:
                continue
            seen.add(stripped)
            entry = f"L{idx + 1}: {stripped}"
            if used + len(entry) + 1 > max_chars:
                break
            picked.append(entry)
            used += len(entry) + 1
    if not picked:
        return None
    omitted = max(0, len(lines) - len(picked))
    header = f"[Extracted {len(picked)} diagnostic line(s), {omitted} omitted]\n"
    body = "\n".join(picked)
    if len(header) + len(body) > max_chars:
        return body[:max_chars]
    return header + body


@dataclass(frozen=True)
class RetainedOutput:
    preview: str
    artifact_id: str | None
    original_chars: int
    retained: bool


def retain_tool_output(
    raw_output: str,
    *,
    threshold_chars: int,
    artifact_tools: Any,
    workspace_id: str,
    conversation_id: str,
    turn_id: str,
    tool_name: str,
    shell_wire: bool = False,
) -> RetainedOutput:
    """Redact and persist the complete payload before substituting a bounded preview."""
    text = redact(str(raw_output))
    if len(text) <= max(1, int(threshold_chars)) or artifact_tools is None:
        return RetainedOutput(text, None, len(text), False)
    try:
        artifact = artifact_tools.put(
            workspace_id=workspace_id,
            content=text,
            artifact_type="TOOL_OUTPUT",
            summary=f"Large output from tool {tool_name}",
            conversation_id=conversation_id,
            turn_id=turn_id,
        )
    except Exception:
        return RetainedOutput("[Host could not retain this output for later recovery.]\n" + text, None, len(text), False)
    normalized = normalize_terminal_output(text)
    excerpt_cap = 4000 if shell_wire else 1400
    excerpt_size = min(excerpt_cap, max(200, int(threshold_chars) // 2))
    half = excerpt_size // 2
    diag = extract_compact_diagnostics(normalized, max_chars=excerpt_size)
    snippet = diag if diag is not None else f"{normalized[:half]}\n[... omitted ...]\n{normalized[-half:]}"
    footer = (
        "[Preview only; the retained output is not accessible through shell. "
        "Omitted content may not be recoverable by the model.]"
        if shell_wire
        else "[Preview only; use artifacts.hydrate with artifact_id and offset "
        "for bounded pages. Do not re-read an entire large artifact.]"
    )
    preview = (
        f"[Large tool output saved to Artifact ID {artifact.id} "
        f"({len(text)} chars).]\n"
        f"{snippet}\n"
        f"{footer}"
    )
    return RetainedOutput(preview, artifact.id, len(text), True)
