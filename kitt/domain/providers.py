"""Domain entities, enums, descriptors and exception hierarchy for LLM providers."""
from __future__ import annotations

from kitt.domain.entities import DEFAULT_CONTEXT_WINDOW

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Tuple


class FinalResponse(str):
    """Provider-typed final text that must never be scanned for tool calls."""


class ShellResponse(str):
    """Untrusted shell wire output awaiting authoritative host parsing."""


class ProviderDiscoveryStatus(Enum):
    SUCCESS = "SUCCESS"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    AUTH_INVALID = "AUTH_INVALID"
    RATE_LIMITED = "RATE_LIMITED"
    TIMEOUT = "TIMEOUT"
    UNREACHABLE = "UNREACHABLE"
    INVALID_RESPONSE = "INVALID_RESPONSE"
    UNSUPPORTED = "UNSUPPORTED"
    NO_MODELS = "NO_MODELS"


# --- Provider & Model Descriptors ---

@dataclass(frozen=True)
class ProviderDescriptor:
    id: str
    name: str
    protocol: Optional[str] = None  # e.g. "ollama-chat", "openai-chat-completions", "openai-responses", "anthropic-messages", "gemini-generate-content"
    base_url: Optional[str] = None
    default_base_url: Optional[str] = None
    env_vars: Tuple[str, ...] = ()
    auth_methods: Tuple[str, ...] = ("api_key",)
    local: bool = False
    custom: bool = False
    supports_model_discovery: bool = True
    supports_custom_base_url: bool = True
    source: str = "models.dev"
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ModelDescriptor:
    provider_id: str
    id: str
    name: str
    context_window: Optional[int] = DEFAULT_CONTEXT_WINDOW
    max_output_tokens: Optional[int] = 4096
    supports_tools: bool = False
    supports_reasoning: bool = False
    supports_thinking: bool = False
    supports_json: bool = False
    supports_grammar: bool = False
    family: Optional[str] = None
    quantization: Optional[str] = None
    capabilities: Tuple[str, ...] = ()
    supports_temperature: bool = True
    supports_attachments: bool = False
    input_modalities: FrozenSet[str] = frozenset({"text"})
    output_modalities: FrozenSet[str] = frozenset({"text"})
    cost_input: Optional[Decimal] = None
    cost_output: Optional[Decimal] = None
    raw_metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class ModelDiscoveryResult:
    status: ProviderDiscoveryStatus
    models: List[ModelDescriptor] = field(default_factory=list)
    message: Optional[str] = None


@dataclass
class ProviderHealth:
    status: str  # "healthy", "degraded", "unhealthy", "unreachable"
    latency_ms: Optional[float] = None
    authenticated: Optional[bool] = None
    models_available: Optional[int] = None
    error_code: Optional[str] = None


# --- Exception Hierarchy ---

class ProviderError(Exception):
    """Base exception for all provider operations."""


class ProviderAuthError(ProviderError):
    """Raised when authentication fails (401, 403, missing credentials)."""


class ProviderRateLimitError(ProviderError):
    """Raised when rate limits are exceeded (429)."""
    def __init__(self, message: str, retry_after: Optional[float] = None):
        super().__init__(message)
        self.retry_after = retry_after


class ProviderTimeoutError(ProviderError):
    """Raised when network or API request times out."""


class ProviderConnectionError(ProviderError):
    """Raised when endpoint is unreachable, DNS fails, or connection is refused."""


class ProviderProtocolError(ProviderError):
    """Raised when API returns malformed JSON or unexpected schema."""


class ProviderRecoverableError(ProviderProtocolError):
    """Raised when the provider rejected only the current model response.

    The transport/session is still valid, so callers may offer an explicit
    continue/retry action without reconnecting or replaying completed tools.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "provider_recoverable_error",
        recovery_action: str = "continue",
    ):
        super().__init__(message)
        self.code = code
        self.recovery_action = recovery_action


class ProviderContextOverflowError(ProviderProtocolError):
    """The provider rejected input that exceeds its context window."""


class ProviderOutputLimitError(ProviderProtocolError):
    """Raised when a provider explicitly reports max-output truncation."""


class ProviderModelNotFoundError(ProviderError):
    """Raised when requested model is not found in provider (404)."""


class ProviderCapabilityError(ProviderError):
    """Raised when model does not support a required capability (e.g. tools)."""


@dataclass
class LLMRequest:
    model: str
    messages: List[Dict[str, Any]]
    system_prompt: Optional[str] = None
    response_format: Optional[str] = None
    tool_definitions: List[Dict[str, Any]] = field(default_factory=list)
    context_envelope: Optional[Dict[str, Any]] = None
    request_metadata: Optional[Dict[str, Any]] = None
    usage_callback: Optional[Callable[[Dict[str, Any]], None]] = None
    temperature: float = 0.0
    context_window: int = DEFAULT_CONTEXT_WINDOW
    max_output_tokens: int = 4096
    keep_alive: Optional[str] = None
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    timeout_seconds: int = 300
    extra_headers: Dict[str, str] = field(default_factory=dict)
    prompt_cache_key: Optional[str] = None
    # Opaque stable conversation identity (digest, never the raw id).
    # Adapters may use it to keep server-side prompt-cache state for one
    # conversation together; how is an adapter detail.
    conversation_key: Optional[str] = None
    # Structured output: JSON Schema dict when the caller has one.
    response_schema: Optional[Dict[str, Any]] = None
    # Native function calling was negotiated for this request.
    native_tools: bool = False
    # Caller wants exactly one structured action object back instead of
    # free text. How a provider enforces that is an adapter detail;
    # with response_schema set the schema describes the action.
    structured_action: bool = False
    wire_format: str = "json"
    think: Optional[bool] = None
    reasoning_effort: Optional[int] = None
    # Keep assistant <think> blocks on the wire for servers whose
    # prompt cache keys on the exact generated prefix (adapter detail
    # how); default strips reasoning from history as before.
    preserve_thinking: bool = False
    sampling: Dict[str, Any] = field(default_factory=dict)
