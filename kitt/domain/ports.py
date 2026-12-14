"""Host storage boundary required by context eviction."""
from __future__ import annotations

from typing import Any, Protocol


class StoredArtifact(Protocol):
    @property
    def id(self) -> str: ...


class ArtifactStore(Protocol):
    def put(
        self, workspace_id: str, content: str | bytes, artifact_type: str, summary: str,
        conversation_id: str | None = None, turn_id: str | None = None,
        sensitivity: str = "NORMAL", metadata: dict[str, Any] | None = None,
        expires_at: float | None = None,
    ) -> StoredArtifact: ...
