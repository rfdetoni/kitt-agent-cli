"""Tool execution result contract, independent of dispatch and adapters."""

from dataclasses import dataclass, field
from typing import Any, Dict, Optional


@dataclass
class ToolResult:
    success: bool
    output: str
    error: Optional[str] = None
    bytes_count: int = 0
    truncated: bool = False
    requires_approval: bool = False
    metadata: Dict[str, Any] = field(default_factory=dict)
