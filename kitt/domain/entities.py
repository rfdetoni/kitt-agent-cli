from __future__ import annotations

from pathlib import Path
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Literal


DEFAULT_CONTEXT_WINDOW = 32768
DEFAULT_MAX_FILE_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class WorkspaceIdentity:
    """Persisted workspace ID and canonical root, independent of storage."""

    id: str
    canonical_root: Path
    canonical_path_hash: str

    def __getitem__(self, key: str):
        if key == "id":
            return self.id
        if key == "canonical_path_hash":
            return self.canonical_path_hash
        if key == "canonical_root":
            return self.canonical_root
        if key == "git_root":
            return str(self.canonical_root)
        if key == "display_name":
            return self.canonical_root.name
        raise KeyError(key)


TaskType = Literal[
    "context-gather",
    "summarize",
    "code-generation",
    "code-edit",
    "validate-diff",
]

TaskIntent = Literal[
    "ASK",
    "PLAN",
    "IMPLEMENT",
    "DEBUG",
    "TEST",
    "REVIEW",
    "DOCUMENT",
    "REFACTOR",
    "UNKNOWN",
]

RiskLevel = Literal["LOW", "MEDIUM", "HIGH"]
Permission = Literal["ALLOW", "ASK", "DENY"]
ConstraintKind = Literal["NEGATIVE", "MANDATORY", "LIMIT", "SCOPE"]
SourceKind = Literal[
    "USER_LITERAL",
    "DETERMINISTIC",
    "LLM_NORMALIZED",
    "REPOSITORY_EVIDENCE",
    "TOOL_RESULT",
]


@dataclass
class SemanticConfidence:
    intent: float = 1.0
    goal: float = 1.0
    targets: float = 1.0
    constraints: float = 1.0
    actions: float = 1.0
    overall: float = 1.0

    @classmethod
    def from_overall(cls, val: float) -> SemanticConfidence:
        return cls(
            intent=val,
            goal=val,
            targets=val,
            constraints=val,
            actions=val,
            overall=val,
        )


@dataclass
class Constraint:
    text: str
    kind: ConstraintKind
    source_start: int
    source_end: int
    mandatory: bool = True
    source: SourceKind = "USER_LITERAL"


@dataclass
class SemanticTask:
    original_prompt: str
    intent: TaskIntent = "UNKNOWN"
    secondary_intents: List[TaskIntent] = field(default_factory=list)
    goal: str = ""
    actions: List[str] = field(default_factory=list)
    symbols: List[str] = field(default_factory=list)
    paths: List[str] = field(default_factory=list)
    technologies: List[str] = field(default_factory=list)
    constraints: List[Constraint] = field(default_factory=list)
    validation_hints: List[str] = field(default_factory=list)
    risk: RiskLevel = "LOW"
    confidence: float = 1.0
    semantic_confidence: SemanticConfidence = field(default_factory=SemanticConfidence)
    enriched_brief: str = ""

    def fingerprint(self) -> str:
        import hashlib
        import json

        payload = {
            "intent": self.intent,
            "goal": self.goal.strip().lower(),
            "paths": sorted(self.paths),
            "symbols": sorted(self.symbols),
            "constraints": sorted(c.text.strip().lower() for c in self.constraints),
        }
        raw = json.dumps(payload, sort_keys=True).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def to_execution_prompt(self) -> str:
        parts = [f"Intent: {self.intent}"]
        if self.goal:
            parts.append(f"Goal:\n{self.goal}")
        if self.actions:
            parts.append("Actions:\n" + "\n".join(f"- {action}" for action in self.actions))
        targets = list(dict.fromkeys(self.paths + self.symbols))
        if targets:
            parts.append("Targets:\n" + "\n".join(f"- {target}" for target in targets))
        if self.validation_hints:
            parts.append(
                "Validation:\n" + "\n".join(f"- {hint}" for hint in self.validation_hints)
            )
        return "\n\n".join(parts)


@dataclass
class ContextPlan:
    search_queries: List[str] = field(default_factory=list)
    candidate_symbols: List[str] = field(default_factory=list)
    preferred_paths: List[str] = field(default_factory=list)
    enabled_tools: List[str] = field(default_factory=list)
    instruction_modules: List[str] = field(default_factory=list)
    validation_commands: List[str] = field(default_factory=list)
    include_original_prompt: bool = True
    confidence: float = 1.0
    graph_hops: int = 1


@dataclass
class Tag:
    kind: str
    name: str
    line: int
    signature: str
    sub_kind: Optional[str] = None
    end_line: Optional[int] = None
    qualified_name: Optional[str] = None


@dataclass
class FileTags:
    path: str
    tags: List[Tag]


@dataclass
class ContextBlock:
    path: str
    content: str
    token_count: int = 0


@dataclass
class TaskFocus:
    focus_files: List[str] = field(default_factory=list)
    focus_symbols: List[str] = field(default_factory=list)


@dataclass
class EditBlock:
    file_path: str
    search_content: str
    replace_content: str
    is_new_file: bool = False
    is_deletion: bool = False


@dataclass
class FileSnapshot:
    relative_path: str
    existed: bool
    content: Optional[str] = None


@dataclass
class ChangeSet:
    id: str
    timestamp: float
    description: str
    snapshots: List[FileSnapshot] = field(default_factory=list)


@dataclass
class EditResult:
    success: bool
    applied_files: List[str] = field(default_factory=list)
    created_files: List[str] = field(default_factory=list)
    deleted_files: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    changeset: Optional[ChangeSet] = None


@dataclass
class ModelProfile:
    backend: str
    model: str
    base_url: str = "http://localhost:11434"
    api_key: str = field(default="", repr=False)
    credential_ref: Optional[str] = field(default=None, repr=False)
    protocol: Optional[str] = None
    context_window: int = DEFAULT_CONTEXT_WINDOW
    max_output_tokens: int = 1200
    temperature: float = 0.0
    supports_tools: bool = False
    supports_json: bool = False
    # Server-side grammar-constrained decoding (discovered, neutral:
    # which wire field carries it is an adapter detail).
    supports_grammar: bool = False
    supports_prompt_cache: bool = False
    keep_alive: Optional[str] = None
    request_timeout_seconds: int = 300
    enforce_local_limits: bool = True
    # Local-model controls; None means "use the family/tier default".
    top_p: Optional[float] = None
    repeat_penalty: Optional[float] = None
    seed: Optional[int] = None
    think: Optional[bool] = None
    discovered_context_window: Optional[int] = None
    # Discovered model facts (neutral): hybrid reasoning capability and
    # quantization level, when discovery reported them. They key the
    # persisted token calibration and the think-off action-round default.
    supports_thinking: bool = False
    quantization: Optional[str] = None
    wire_format: str = "shell"
    tier: Optional[str] = None  # tiny/small/medium capability, independent of allocation
    action_rounds_think_off: Optional[bool] = None
    trust_local_network: bool = False
    # None migrates legacy profiles conservatively; False pins the numeric
    # user cap even when a selected server reports more allocated context.
    auto_context: Optional[bool] = None


@dataclass
class RouterConfig:
    profiles: Dict[str, ModelProfile] = field(default_factory=dict)
    routing: Dict[str, str] = field(default_factory=dict)
    custom_providers: list[dict] = field(default_factory=list)


@dataclass
class TaskStep:
    tool_name: Optional[str] = None
    command: Optional[str] = None
    prompt: Optional[str] = None
