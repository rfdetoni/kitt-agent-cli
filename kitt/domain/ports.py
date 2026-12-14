"""Host boundaries for context persistence and model execution."""
from __future__ import annotations

from typing import Any, Iterator, Optional, Protocol

from kitt.domain.providers import LLMRequest, ModelDiscoveryResult, ProviderHealth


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


class ModelProvider(Protocol):
    """Protocol implemented by model providers."""

    def stream(self, request: LLMRequest) -> Iterator[str]:
        ...

    def list_models(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: float = 5.0,
    ) -> ModelDiscoveryResult:
        ...

    def health(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: float = 5.0,
    ) -> ProviderHealth:
        ...
