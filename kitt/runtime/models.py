"""Runtime execution result contract, independent of concrete executors."""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class SafeRuntimeResult:
    success: bool
    operation: str
    data: Any = None
    error: Optional[str] = None
    context_handles: List[str] = field(default_factory=list)
    tokens_saved: int = 0
    duration_ms: float = 0.0
    requires_approval: bool = False
    approval_action: Optional[str] = None
    approval_payload: Optional[Dict[str, Any]] = None
    required_capability: Optional[str] = None
    resume_tool_name: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RuntimeOperationSpec:
    name: str
    required_capability: Optional[str]
    policy_tool_action: Optional[str] = None
    sensitive: bool = False
    resume_tool_name: Optional[str] = None
    risk_cost: int = 0
    sandbox_profile: Optional[str] = None
