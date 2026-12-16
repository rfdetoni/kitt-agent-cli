from __future__ import annotations

from kitt.domain.entities import DEFAULT_CONTEXT_WINDOW

import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from kitt.adapters.providers.backends.base import is_context_overflow_message


_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]|\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")


def safe_text(value: object) -> str:
    return _CONTROL.sub("", str(value)).replace("\r\n", "\n").replace("\r", "\n")


def _extract_provider_detail(text: str) -> str:
    """Pull a concise message out of embedded provider JSON payloads when present."""
    clean = " ".join(text.split())
    brace = clean.find("{")
    if 0 <= brace and len(clean) - brace <= 4096:
        tail = clean[brace:]
        end = tail.rfind("}")
        if end > 0:
            try:
                parsed = json.loads(tail[: end + 1])
            except (ValueError, RecursionError):
                parsed = None
            if isinstance(parsed, dict):
                err = parsed.get("error") if isinstance(parsed.get("error"), dict) else parsed
                msg = err.get("message") if isinstance(err, dict) else None
                if isinstance(msg, str) and msg.strip():
                    prefix = clean[:brace].rstrip(" -:")
                    msg_clean = " ".join(msg.split())
                    return f"{prefix}: {msg_clean}" if prefix else msg_clean
    return clean


def format_user_error(raw_error: object) -> tuple[str, str, str]:
    """Return (title, detail, hint) for TUI and plain-mode error rendering."""
    cleaned = safe_text(raw_error or "Erro durante o processamento")
    detail = _extract_provider_detail(cleaned)
    if len(detail) > 280:
        detail = detail[:277] + "..."
    lowered = f"{cleaned} {detail}".casefold()

    if (
        is_context_overflow_message(lowered)
        or "protected user intent" in lowered
        or "exceed available input context" in lowered
        or "limite do chat atingido" in lowered
    ):
        return (
            "LIMITE DE CONTEXTO ATINGIDO",
            detail,
            "Use /compact para compactar o histórico, /clear para nova sessão, ou leia trechos menores (start_line/end_line).",
        )
    if "output limit" in lowered or "token limit was reached" in lowered:
        return (
            "LIMITE DE SAÍDA ATINGIDO",
            detail,
            "Peça uma etapa menor por vez ou aumente max_output_tokens do modelo.",
        )
    if "rate limit" in lowered or "http 429" in lowered or "quota" in lowered or "too many requests" in lowered:
        return (
            "LIMITE DE TAXA (RATE LIMIT)",
            detail,
            "Aguarde alguns segundos e tente novamente, ou troque de modelo com /model.",
        )
    if "authentication failed" in lowered or "http 401" in lowered or "http 403" in lowered or "api key" in lowered:
        return (
            "ERRO DE AUTENTICAÇÃO",
            detail,
            "Verifique a chave de API/credenciais em /provider.",
        )
    if "timed out" in lowered or "timeout" in lowered or "http 408" in lowered or "http 504" in lowered:
        return (
            "TEMPO LIMITE EXCEDIDO",
            detail,
            "Verifique a conectividade ou tente novamente com um pedido menor.",
        )
    if (
        "could not connect" in lowered
        or "connection refused" in lowered
        or "provider server error" in lowered
        or "http 500" in lowered
        or "http 502" in lowered
        or "http 503" in lowered
    ):
        return (
            "FALHA DE CONEXÃO COM O PROVEDOR",
            detail,
            "Verifique se o provedor/servidor local está ativo e acessível.",
        )
    if "not found" in lowered or "http 404" in lowered:
        return (
            "MODELO OU ENDPOINT NÃO ENCONTRADO",
            detail,
            "Verifique o modelo em /model ou a URL configurada em /provider.",
        )
    return ("PROCESSO FALHOU", detail, "")


import time

@dataclass
class TranscriptBlock:
    id: str
    kind: Literal["user", "assistant", "tool", "system", "error", "thought", "context"]
    text: str = ""
    status: str | None = None
    collapsed: bool = False
    call_id: str | None = None
    started_at: float = field(default_factory=time.time)
    duration_ms: int | None = None
    tokens: int = 0
    metadata: dict[str, object] = field(default_factory=dict)


import time


@dataclass
class AgentTaskStep:
    id: str
    name: str
    role: str
    status: Literal["pending", "running", "done", "error", "cancelled"] = "pending"
    summary: str = ""
    progress: int = 0
    tokens: int = 0
    time_ms: int = 0
    kind: Literal["pipeline", "child_agent"] = "pipeline"
    child_id: str | None = None
    lane: int = 0
    scanner_phase: int = 0
    started_at: float = field(default_factory=time.time)
    error_message: str | None = None


@dataclass
class ContextRunStats:
    filter_source: str = ""          # LLM | DETERMINISTIC_BYPASS | FALLBACK
    filter_fallback_reason: str = ""
    filter_latency_ms: float = 0.0
    intent: str = ""
    index_state: str = ""            # READY | PARTIAL | BOOTSTRAP | DEGRADED | EMPTY
    index_generation: int = 0
    selected_count: int = 0
    rejected_count: int = 0
    context_tokens: int = 0
    coverage: float = 1.0
    degraded: bool = False
    duration_ms: int = 0
    index_scanned: int = 0
    index_updated: int = 0
    index_deleted: int = 0
    partial_reason: str = ""
    resolved_count: int = 0


@dataclass
class Toast:
    text: str
    persistent: bool = False
    created_at: float = field(default_factory=time.time)
    duration: float = 4.0


@dataclass
class UIState:
    route: str = "home"
    workspace_name: str = "Local Workspace"
    workspace_path: str = "."
    current_branch: str = ""
    active_conversation_id: str | None = None
    active_turn_id: str | None = None
    small_model: str = "context"
    large_model: str = "execution"
    reasoning_effort: int = 50
    reasoning_controls_visible: bool = True
    status_text: str = "SYSTEM ONLINE"
    is_thinking: bool = False
    is_executing_tool: bool = False
    active_tool_name: str | None = None
    active_tasks: list[AgentTaskStep] = field(default_factory=list)
    sidebar_open: bool = False
    mouse_enabled: bool = True
    active_overlay: str | None = None
    overlay_stack: list[str] = field(default_factory=list)
    transcript: list[TranscriptBlock] = field(default_factory=list)
    transcript_sequence: int = 0
    # Render only a moving tail window during normal operation. Scrolling upward
    # expands the window in bounded chunks until the complete retained transcript
    # is available.
    transcript_window_blocks: int = 120
    transcript_window_step: int = 120
    pending_approvals: list[dict[str, Any]] = field(default_factory=list)
    pending_recovery: dict[str, Any] | None = None
    toasts: list[Toast] = field(default_factory=list)
    input_draft: str = ""
    tokens_used: int = 0
    context_window: int = DEFAULT_CONTEXT_WINDOW
    gross_saved_tokens: int = 0
    net_saved_tokens: int = 0
    context_stats: ContextRunStats = field(default_factory=ContextRunStats)
    follow_tail: bool = True
    unseen_output: bool = False
    scanner_step: int = 0
    planning_mode: bool = False
    contract_phase: str = ""
    contract_attempt: int = 0
    contract_max_attempts: int = 0
    contract_phase_started_at: float = 0.0
    turn_mode: Literal["code", "plan", "ask"] = "code"
    width: int = 80
    height: int = 24
    turn_started_at: float = field(default_factory=time.time)

    def init_turn_tasks(self, prompt: str) -> None:
        self.active_tasks = [
            AgentTaskStep(
                id="core",
                name="Agente Principal (K.I.T.T.)",
                role=self.large_model,
                status="running",
                summary=f"Processando prompt ({len(prompt)} chars)...",
                progress=15,
                kind="core_agent",
            )
        ]

    def upsert_child_task(self, child_id: str, name: str, status: str,
                           summary: str = "", progress: int = 0) -> None:
        """Cria ou atualiza a linha do dashboard para um agente filho."""
        existing = next((t for t in self.active_tasks if t.child_id == child_id), None)
        if existing:
            existing.status = status
            existing.summary = safe_text(summary)
            existing.progress = progress
            return
        lane = len([t for t in self.active_tasks if t.kind == "child_agent"])
        self.active_tasks.append(AgentTaskStep(
            id=f"child-{child_id}", name=name, role="child_agent", status=status,
            summary=safe_text(summary), progress=progress, kind="child_agent",
            child_id=child_id, lane=lane + 1, scanner_phase=(lane + 1) * 5,
        ))

    def active_agent_count(self) -> int:
        return sum(1 for t in self.active_tasks if t.status in {"running", "pending"})

    @property
    def overall_progress(self) -> int:
        if not self.active_tasks:
            return 0
        active = [t for t in self.active_tasks if t.status != "pending"]
        if not active:
            return 0
        return sum(t.progress for t in active) // len(active)

    @property
    def pending_approval(self) -> dict[str, Any] | None:
        return self.pending_approvals[0] if self.pending_approvals else None

    def add_toast(self, message: str, persistent: bool = False, duration: float = 4.0) -> None:
        self.toasts.append(Toast(safe_text(message), persistent, created_at=time.time(), duration=duration))
        del self.toasts[:-5]

    def active_toasts(self) -> list[Toast]:
        now = time.time()
        return [t for t in self.toasts if t.persistent or (now - t.created_at < t.duration)]

    def clear_toasts(self) -> None:
        self.toasts.clear()


    def append_message(self, role: str, content: str) -> None:
        kind = role if role in {"user", "assistant", "tool", "system", "error", "context"} else "system"
        self.transcript_sequence += 1
        self.transcript.append(
            TranscriptBlock(f"block-{self.transcript_sequence}", kind, safe_text(content))
        )
        del self.transcript[:-500]
        if self.follow_tail:
            self.reset_transcript_window()

    def expand_transcript_window(self, blocks: int | None = None) -> None:
        step = max(1, int(blocks or self.transcript_window_step))
        self.transcript_window_blocks = min(
            max(len(self.transcript), 1),
            max(self.transcript_window_blocks, 1) + step,
        )

    def show_full_transcript(self) -> None:
        self.transcript_window_blocks = max(len(self.transcript), 1)

    def reset_transcript_window(self) -> None:
        self.transcript_window_blocks = min(
            max(len(self.transcript), 1),
            max(120, int(self.transcript_window_step)),
        )

    def push_overlay(self, name: str) -> None:
        if name in self.overlay_stack:
            self.overlay_stack.remove(name)
        self.overlay_stack.append(name)
        self.active_overlay = name

    def pop_overlay(self) -> str | None:
        closed = self.overlay_stack.pop() if self.overlay_stack else self.active_overlay
        self.active_overlay = self.overlay_stack[-1] if self.overlay_stack else None
        return closed

    def collapse_toggle_target(self) -> TranscriptBlock | None:
        """Block Ctrl+O acts on: latest thought with content, else last tool."""
        for block in reversed(self.transcript):
            if block.kind == "thought" and str(
                block.metadata.get("thinking_text") or ""
            ).strip():
                return block
        for block in reversed(self.transcript):
            if block.kind in {"tool", "thought"}:
                return block
        return None

    def toggle_last_tool_collapse(self) -> None:
        """Ctrl+O — expande/recolhe o pensamento mais recente (ou última tool)."""
        block = self.collapse_toggle_target()
        if block is not None:
            block.collapsed = not block.collapsed

    def find_running_tool_block(self, call_id: str) -> TranscriptBlock | None:
        return next((b for b in self.transcript if b.call_id == call_id and b.status == "running"), None)
