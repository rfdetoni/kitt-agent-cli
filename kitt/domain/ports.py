"""Host boundaries for context persistence and model execution."""
from __future__ import annotations

from typing import Any, Iterator, Optional, Protocol

from kitt.domain.providers import LLMRequest, ModelDiscoveryResult, ProviderHealth


class ExecutionJournalUnavailable(RuntimeError):
    """The host cannot establish an authoritative execution receipt."""


class ExecutionReceipt(Protocol):
    @property
    def id(self) -> str: ...


class ToolExecutionJournal(Protocol):
    def reserve_tool_execution(
        self, conversation_id: str, turn_id: str, *, execution_id: str,
        tool_call_id: str, tool_name: str, arguments_digest: str,
        side_effecting: bool,
    ) -> dict[str, Any]: ...

    def complete_tool_execution(
        self, conversation_id: str, turn_id: str, *, execution_id: str,
        attempt_id: str, tool_call_id: str, tool_name: str,
        arguments_digest: str, success: bool, output: str, error: str | None,
        metadata: dict[str, Any] | None = None,
    ) -> ExecutionReceipt: ...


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
