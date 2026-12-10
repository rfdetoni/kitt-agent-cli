from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Optional, Tuple


@dataclass(frozen=True)
class SkillDescriptor:
    """Metadata used by the lazy skill selector.

    The descriptor intentionally keeps routing metadata separate from the skill
    body. `selected_content` is populated only after a skill is selected for a
    turn, so callers do not need to inject every active SKILL.md into context.
    """

    name: str
    description: str
    version: str
    author: str
    path: Path
    source: str = "workspace"
    active: bool = True
    trusted: bool = True
    always_apply: bool = False
    priority: int = 0
    globs: Tuple[str, ...] = ()
    depends_on: Tuple[str, ...] = ()
    keywords: Tuple[str, ...] = ()
    body_hint: str = ""
    selected_content: str = ""
    relevance_score: float = 0.0


@dataclass
class SkillResult:
    success: bool
    data: Any = None
    error: Optional[str] = None
    artifacts_created: List[str] = field(default_factory=list)
    duration_ms: float = 0.0


@dataclass
class ExecutableSkillMetadata:
    name: str
    description: str
    version: str = "1.0.0"
    author: str = "Unknown"
    capabilities: List[str] = field(default_factory=list)
    requires_approval: List[str] = field(default_factory=list)
    path: Path = Path(".")
    is_executable: bool = False
