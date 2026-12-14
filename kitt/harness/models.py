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


def _entry_header(entry: HarnessEntry) -> str:
    """Provenance the model can weigh: who recorded it, how sure, how old."""
    from datetime import datetime, timezone

    created = "unknown"
    if entry.created_at:
        try:
            created = datetime.fromtimestamp(
                float(entry.created_at), tz=timezone.utc
            ).date().isoformat()
        except (OverflowError, OSError, ValueError):
            created = "unknown"
    return (
        f"[{entry.scope}/{entry.name} source={entry.created_by or 'unknown'} "
        f"confidence={float(entry.confidence):.2f} created={created} "
        f"version={entry.version}]"
    )


def render_harness_prompt(entries: Iterable[HarnessEntry], max_chars: int) -> str:
    """Render the ordered prefix that fits, keeping each entry intact."""
    if max_chars < 0:
        raise ValueError("max_chars must be non-negative")
    if max_chars == 0:
        return ""
    blocks = []
    used = 0
    for entry in entries:
        block = f"{_entry_header(entry)}\n{entry.content}"
        separator_size = 2 if blocks else 0
        if used + separator_size + len(block) > max_chars:
            break
        blocks.append(block)
        used += separator_size + len(block)
    return "\n\n".join(blocks)
