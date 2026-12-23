import hashlib
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Set, Optional, Any
from kitt.tools.approval import ApprovalGrant
from kitt.adapters.providers.attachments import is_binary_attachment_path


if TYPE_CHECKING:
    from kitt.core.progress_tracker import CrossTurnProgress


def execution_profile_id(profile) -> str:
    """Compare a model transport without persisting URLs or credentials."""
    fields = tuple(str(getattr(profile, key, "") or "").strip() for key in (
        "backend", "protocol", "model", "base_url",
    ))
    return hashlib.sha256(repr(fields).encode()).hexdigest()


@dataclass
class TurnCommand:
    """Command payload representing a single scoped turn execution request."""
    conversation_id: str
    prompt: str
    mode: str = "auto"
    explicit_files: Set[str] = field(default_factory=set)
    no_history: bool = False
    dry_run: bool = False
    approval_grant: Optional[ApprovalGrant] = None
    security_context: Optional[Any] = None
    turn_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    attachments: Set[str] = field(default_factory=set)
    agent_role: Optional[str] = None
    progress_history: Optional["CrossTurnProgress"] = field(default=None, repr=False, compare=False)
    rescue_retry_profile: Optional[tuple[str, str]] = field(default=None, repr=False, compare=False)
    rescue_observed_profile_id: str = field(default="", init=False, repr=False, compare=False)
    rescue_stalled_call_id: str = field(default="", init=False, repr=False, compare=False)
    harness_goal_trial: bool = field(default=False, repr=False, compare=False)
    operator_prompt: str | None = field(default=None, repr=False, compare=False)
    harness_trial: Optional[Any] = field(default=None, init=False, repr=False, compare=False)
    rescue_completed_effects: frozenset[str] = field(default_factory=frozenset, repr=False, compare=False)

    def __post_init__(self) -> None:
        explicit = set(self.explicit_files or ())
        attachments = set(self.attachments or ())
        implicit = {path for path in explicit if is_binary_attachment_path(path)}
        self.explicit_files = explicit - implicit
        self.attachments = attachments | implicit

