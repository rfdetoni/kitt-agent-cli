from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class HarnessEntry:
    id: str
    entry_kind: str
    scope: str
    name: str
    content: str
    confidence: float
    status: str
    version: int
    content_hash: str
    created_at: float
    created_by: str
    workspace_id: str | None = None
    conversation_id: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)
    supersedes_id: str | None = None


@dataclass(frozen=True)
class RefinementProposal:
    id: str
    conversation_id: str | None
    proposal: dict[str, Any]
    before_snapshot: dict[str, Any]
    state: str
    created_at: float
    after_snapshot: dict[str, Any] | None = None


def render_harness_prompt(entries: Iterable[HarnessEntry], max_chars: int) -> str:
    """Render the ordered prefix that fits, keeping each entry intact."""
    if max_chars < 0:
        raise ValueError("max_chars must be non-negative")
    if max_chars == 0:
        return ""
    blocks = []
    used = 0
    for entry in entries:
        # Include brackets, slash, newline and inter-block separators before allocation.
        size = len(entry.scope) + len(entry.name) + len(entry.content) + 4
        separator_size = 2 if blocks else 0
        if used + separator_size + size > max_chars:
            break
        blocks.append(f"[{entry.scope}/{entry.name}]\n{entry.content}")
        used += separator_size + size
    return "\n\n".join(blocks)
