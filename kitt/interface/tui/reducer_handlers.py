"""Event-specific reducer handlers for K.I.T.T. TUI state."""
from __future__ import annotations

import time
from typing import TYPE_CHECKING
from kitt.core.turn_events import (
    ApprovalRequired,
    ContractProgress,
    TextDelta,
    ToolCallProposed,
    ToolCompleted,
    ToolStarted,
    TurnCancelled,
    TurnCompleted,
    TurnFailed,
    TurnStarted,
    ChildAgentSpawned,
    ChildAgentProgress,
    ChildAgentFinished,
    ThinkingStarted,
    ThinkingDelta,
    ThinkingCompleted,
    FilterCompleted,
    ContextResolved,
    ContextBuildCompleted,
)
from kitt.interface.tui.state import AgentTaskStep, TranscriptBlock, UIState, format_user_error, safe_text
from kitt.interface.tui.surface_renderer import surface_fragments

if TYPE_CHECKING:
    pass


_REASONING_SUMMARY_KEY = "__reasoning_summary"


def _tool_reasoning_summary(args: object) -> str:
    if not isinstance(args, dict):
        return ""
    raw = args.get(_REASONING_SUMMARY_KEY)
    if not isinstance(raw, str):
        return ""
    return safe_text(" ".join(raw.split()))[:400].strip()


def _tool_display_text(bullet_text: str, reasoning_summary: str) -> str:
    if not reasoning_summary:
        return bullet_text
    return f"▸ {reasoning_summary}\n  {bullet_text}"


def handle_turn_started(state: UIState, event: TurnStarted) -> None:
    now = time.time()
    for block in state.transcript:
        if block.status in ("running", "streaming", "waiting_approval"):
            elapsed = max(0.1, now - block.started_at) if block.started_at else 0.1
            block.duration_ms = int(elapsed * 1000)
            block.status = "done"
            if block.kind == "thought":
                block.text = f"▸ Pensou por {elapsed:.0f}s"
            elif block.kind == "tool":
                clean_text = block.text.replace(" ⏸ (aguardando aprovação)", "").replace(" ⏸", "").strip()
                if not any(clean_text.endswith(g) for g in ("✔", "✖", "∅", "⏸")):
                    clean_text = f"{clean_text} ({elapsed:.1f}s) ✔"
                block.text = clean_text

    state.route = "session"
    state.active_turn_id = event.turn_id
    state.active_conversation_id = event.conversation_id
    if state.pending_recovery is not None:
        state.clear_toasts()
    state.pending_recovery = None
    state.is_thinking = True
    state.status_text = "SCANNING"
    state.contract_phase = ""
    state.contract_attempt = 0
    state.contract_max_attempts = 0
    state.contract_phase_started_at = 0.0

    pending_prompt = next(
        (
            block
            for block in reversed(state.transcript)
            if block.kind == "user"
            and block.metadata.get("pending_turn_start") is True
        ),
        None,
    )
    if pending_prompt is not None and pending_prompt.text == safe_text(event.prompt):
        pending_prompt.metadata.pop("pending_turn_start", None)
    else:
        state.append_message("user", event.prompt)

    state.init_turn_tasks(event.prompt)
    state.turn_started_at = time.time()


def handle_contract_progress(state: UIState, event: ContractProgress) -> None:
    """Display host-verified phase and truthful LLM waiting time (never fake %)."""
    attempt = max(0, int(event.attempt))
    maximum = max(1, int(event.max_attempts))
    phase = event.phase
    step = f"{attempt}/{maximum}"
    if phase == "generating":
        status = f"PLANNING {step}"
        summary = f"Gerando plano com LLM (tentativa {step}); aguardando resposta, ainda sem execução."
    elif phase == "checking":
        status = f"PLAN CHECK {step}"
        summary = f"Checagem local do plano: estrutura, dependências, caminhos e checks (tentativa {step}); sem nova chamada LLM."
    elif phase == "revising":
        status = f"REVISING {step}"
        summary = f"Host encontrou {max(0, event.issues)} erro(s) de estrutura; corrigindo na tentativa {step}."
    elif phase == "rejected":
        status, summary = "PLAN REJECTED", "Tentativas esgotadas; execução não iniciada."
    elif phase == "accepted":
        status, summary = "PLAN VALID", "Plano aprovado pelo host; preparando agendamento."
    elif phase == "scheduled":
        status, summary = "SCHEDULED", f"Contrato agendado com {max(0, event.total)} etapas; execução iniciará."
    elif phase == "executing":
        count, total = max(0, event.completed), max(0, event.total)
        label = safe_text(event.task_id)[:64] or "FINAL"
        summary = f"Contrato: {count}/{total} etapas concluídas; {label} {safe_text(event.task_state)[:32]}."
        status = "GOAL EXECUTION"
    else:
        return

    now = time.time()
    # Close prior phase in place; this keeps the transcript readable even
    # after long provider waits or repeated reviewer revisions.
    for block in reversed(state.transcript):
        if block.metadata.get("contract_phase") and block.status == "running":
            elapsed = max(0.0, now - block.started_at)
            block.duration_ms = int(elapsed * 1000)
            block.status = "done"
            block.text += f" ({int(elapsed)}s)"
            break
    state.contract_phase = phase
    state.contract_attempt = attempt
    state.contract_max_attempts = maximum
    state.contract_phase_started_at = now
    state.status_text = status
    core_task = next(
        (task for task in state.active_tasks if task.id == "core" or task.kind == "core_agent"),
        None,
    )
    if core_task:
        core_task.status = "running"
        core_task.summary = summary
    if phase == "executing":
        return
    state.transcript_sequence += 1
    state.transcript.append(
        TranscriptBlock(
            id=f"contract-phase-{state.transcript_sequence}",
            kind="system",
            text=f"◈ {summary}",
            status="running" if phase in {"generating", "checking"} else "done",
            started_at=now,
            metadata={"contract_phase": phase},
        )
    )
    if not state.follow_tail:
        state.unseen_output = True


def handle_thinking_started(state: UIState, event: ThinkingStarted) -> None:
    if state.contract_phase in {"generating", "checking"}:
        # A nested model call is not a separate stage of the outer contract.
        return
    state.status_text = "THINKING"
    state.transcript.append(TranscriptBlock(
        f"thought-{len(state.transcript)+1}", "thought", "▸ Pensando...", "running",
        collapsed=True,
    ))
    core_task = next((t for t in state.active_tasks if t.id == "core" or t.kind == "core_agent"), None)
    if core_task:
        core_task.status = "running"
        core_task.summary = "Modelo pensando; aguardando primeira resposta visível..."
        core_task.progress = max(core_task.progress, 20)


_THINKING_TEXT_CAP = 65_536


def handle_thinking_delta(state: UIState, event: ThinkingDelta) -> None:
    """Accumulate display-only reasoning in memory (never persisted)."""
    if not event.delta:
        return
    block = next(
        (b for b in reversed(state.transcript)
         if b.kind == "thought" and b.status == "running"),
        None,
    )
    if block is None:
        handle_thinking_started(state, ThinkingStarted())
        block = next(
            (b for b in reversed(state.transcript)
             if b.kind == "thought" and b.status == "running"),
            None,
        )
        if block is None:
            return
    current = str(block.metadata.get("thinking_text") or "")
    if len(current) >= _THINKING_TEXT_CAP:
        block.metadata["thinking_truncated"] = True
        return
    chunk = safe_text(event.delta)
    room = _THINKING_TEXT_CAP - len(current)
    if len(chunk) > room:
        chunk = chunk[:room]
        block.metadata["thinking_truncated"] = True
    block.metadata["thinking_text"] = current + chunk


def handle_thinking_completed(state: UIState, event: ThinkingCompleted) -> None:
    if state.contract_phase in {"generating", "checking"}:
        return
    for block in reversed(state.transcript):
        if block.kind == "thought" and block.status == "running":
            secs = event.duration_ms / 1000
            token_part = f", {event.tokens} tokens" if event.tokens else ""
            thinking_text = str(block.metadata.get("thinking_text") or "")
            lines = thinking_text.count("\n") + 1 if thinking_text.strip() else 0
            lines_part = f", {lines} linhas" if lines else ""
            block.text = f"▸ Pensou por {secs:.0f}s{token_part}{lines_part}"
            block.status = "done"
            block.duration_ms = event.duration_ms
            block.tokens = event.tokens
            break
    state.status_text = "DEVELOPING"
    core_task = next((t for t in state.active_tasks if t.id == "core" or t.kind == "core_agent"), None)
    if core_task:
        core_task.status = "running"
        core_task.summary = "Raciocínio concluído; gerando resposta/código..."
        core_task.progress = 35


def handle_tool_proposed(state: UIState, event: ToolCallProposed, format_bullet) -> None:
    tool_name = event.tool_name or "tool"
    raw_args = event.args if isinstance(event.args, dict) else {}
    reasoning_summary = _tool_reasoning_summary(raw_args)
    display_args = {
        key: value for key, value in raw_args.items()
        if key != _REASONING_SUMMARY_KEY
    }
    bullet_text = format_bullet(tool_name, display_args)
    display_text = _tool_display_text(bullet_text, reasoning_summary)
    state.status_text = (
        f"DEVELOPING: {reasoning_summary[:80]}"
        if reasoning_summary
        else f"DEVELOPING: {tool_name}"
    )

    running_block = next(
        (
            b for b in reversed(state.transcript)
            if b.kind == "tool" and b.status == "running" and not b.call_id
        ),
        None,
    )
    if not running_block:
        metadata = {"reasoning_summary": reasoning_summary} if reasoning_summary else {}
        state.transcript.append(TranscriptBlock(
            f"tool-{len(state.transcript)+1}",
            "tool",
            display_text,
            "running",
            started_at=time.time(),
            metadata=metadata,
        ))
    else:
        running_block.text = display_text
        if reasoning_summary:
            running_block.metadata["reasoning_summary"] = reasoning_summary

    core_task = next((t for t in state.active_tasks if t.id == "core" or t.kind == "core_agent"), None)
    if core_task:
        bytes_gen = display_args.get("bytes", 0)
        target = display_args.get("path", "")
        target_str = f" ({target})" if target else ""
        core_task.status = "running"
        core_task.summary = (
            reasoning_summary
            or f"Gerando payload para {tool_name}{target_str} ({bytes_gen} bytes)..."
        )
        core_task.progress = min(80, 40 + int(bytes_gen / 100))


def handle_text_delta(state: UIState, event: TextDelta) -> None:
    state.status_text = "RESPONDING"
    delta = safe_text(event.delta)
    if state.transcript and state.transcript[-1].kind == "assistant" and state.transcript[-1].status == "streaming":
        state.transcript[-1].text += delta
    else:
        state.transcript.append(TranscriptBlock(f"assistant-{state.active_turn_id or len(state.transcript)}", "assistant", delta, "streaming"))
    if not state.follow_tail:
        state.unseen_output = True

    acc_len = len(state.transcript[-1].text) if state.transcript else 0
    core_task = next((t for t in state.active_tasks if t.id == "core" or t.kind == "core_agent"), None)
    if core_task:
        core_task.status = "running"
        core_task.summary = f"Modelo principal gerando resposta ({acc_len} caracteres)..."
        core_task.progress = min(95, 15 + int(acc_len / 15))


def handle_tool_started(state: UIState, event: ToolStarted, format_bullet) -> None:
    state.is_executing_tool = True
    state.active_tool_name = event.tool_name
    bullet_text = format_bullet(event.tool_name, getattr(event, "args", {}))
    call_id = getattr(event, "call_id", "")

    running_block = next(
        (
            b for b in reversed(state.transcript)
            if b.kind == "tool" and b.status == "running" and not b.call_id
        ),
        None,
    )
    reasoning_summary = ""
    if running_block:
        reasoning_summary = safe_text(
            running_block.metadata.get("reasoning_summary", "")
        ).strip()[:400]
        running_block.text = _tool_display_text(bullet_text, reasoning_summary)
        running_block.call_id = call_id
    else:
        state.transcript.append(TranscriptBlock(
            f"tool-{len(state.transcript)+1}", "tool", bullet_text, "running",
            call_id=call_id, started_at=time.time(),
        ))

    state.status_text = (
        f"TOOL: {reasoning_summary[:80]}"
        if reasoning_summary
        else f"TOOL: {event.tool_name}"
    )

    task_summary = reasoning_summary or bullet_text
    tool_task_id = f"tool-{call_id if call_id else event.tool_name}"
    tool_task = next((t for t in state.active_tasks if t.id == tool_task_id or t.id == "compute"), None)
    if not tool_task:
        tool_task = AgentTaskStep(
            tool_task_id,
            bullet_text,
            event.tool_name,
            "running",
            task_summary,
            50,
        )
        state.active_tasks.append(tool_task)
    else:
        tool_task.status = "running"
        tool_task.summary = task_summary
        tool_task.progress = 50


def handle_tool_completed(state: UIState, event: ToolCompleted) -> None:
    state.is_executing_tool = False
    state.active_tool_name = None
    state.status_text = "PROCESSING"
    call_id = getattr(event, "call_id", "")
    block = state.find_running_tool_block(call_id) if call_id else next(
        (b for b in reversed(state.transcript) if b.kind == "tool" and b.status == "running"), None)
    if block:
        secs = time.time() - block.started_at
        duration_str = f" ({secs:.1f}s)"
        token_str = f", {event.tokens} tok" if event.tokens else ""
        status_glyph = "✔" if event.success else "✖"
        block.text = f"{block.text}{duration_str}{token_str} {status_glyph}"
        block.status = "done" if event.success else "error"
        block.duration_ms = int(secs * 1000)
        block.tokens = event.tokens
        out_str = str(event.output or "")
        is_code_tool = getattr(event, "tool_name", "") in {"read_file", "apply_patch", "python_compute", "write_file"}
        if not event.success and event.error:
            err_raw = safe_text(event.error)
            err_line = " ".join(err_raw.split())
            block.text = f"{block.text}\n    ↳ {err_line[:140]}"
            if len(err_line) > 140 or "\n" in err_raw.strip():
                block.collapsed = True
                block.metadata["full_output"] = err_raw
            elif out_str:
                block.collapsed = True
                block.metadata["full_output"] = safe_text(out_str)
        elif len(out_str) > 120 or "\n" in out_str or is_code_tool:
            block.collapsed = True
            block.metadata["full_output"] = safe_text(out_str)

    metadata = dict(getattr(event, "metadata", {}) or {})
    surface = metadata.get("surface")
    if event.success and isinstance(surface, dict):
        fragments = surface_fragments(surface)
        text = "".join(fragment for _, fragment in fragments).rstrip()
        state.transcript_sequence += 1
        state.transcript.append(
            TranscriptBlock(
                id=f"surface-{state.transcript_sequence}",
                kind="context",
                text=text,
                status="done",
                metadata={"surface": surface},
            )
        )

    tool_task_id = f"tool-{call_id if call_id else event.tool_name}"
    tool_task = next((t for t in state.active_tasks if t.id == tool_task_id or t.id == f"tool-{event.tool_name}"), None)
    if tool_task:
        tool_task.status = "done" if event.success else "error"
        tool_task.summary = f"{tool_task.summary} {'✔' if event.success else '✖'}"
        tool_task.progress = 100


def handle_approval_required(state: UIState, event: ApprovalRequired) -> None:
    conv_id = str(event.conversation_id or "").strip()
    request_id = event.approval_request_id
    if not conv_id or not request_id or any(
        request.get("approval_id") == request_id for request in state.pending_approvals
    ):
        return
    state.status_text = "APPROVAL"
    if not state.pending_approvals:
        state.approval_feedback = ""
    args_dict = event.args if isinstance(event.args, dict) else {}
    patch = args_dict.get("patch", "")
    affected = [args_dict.get("path")] if "path" in args_dict and args_dict.get("path") else ([args_dict.get("file")] if "file" in args_dict and args_dict.get("file") else [])
    state.pending_approvals.append({
        "turn_id": event.turn_id,
        "conversation_id": conv_id,
        "approval_id": event.approval_request_id,
        "workspace_id": event.workspace_id,
        "executable_identity": event.executable_identity,
        "tool_name": event.tool_name,
        "args": event.args,
        "action_hash": event.action_hash,
        "affected_paths": affected,
        "diff_preview": patch,
    })

    # Pause active tool block so timer doesn't tick during user confirmation modal
    running_tool = next((b for b in reversed(state.transcript) if b.kind == "tool" and b.status == "running"), None)
    if running_tool:
        running_tool.status = "waiting_approval"
        if not any(g in running_tool.text for g in ("⏸", "✔", "✖", "∅")):
            running_tool.text = f"{running_tool.text} ⏸ (aguardando aprovação)"



def handle_context_events(state: UIState, event: object) -> None:
    if isinstance(event, FilterCompleted):
        if event.filter_res:
            res = event.filter_res
            state.context_stats.filter_source = str(res.source)
            state.context_stats.filter_fallback_reason = str(res.fallback_reason or "")
            state.context_stats.filter_latency_ms = float(res.latency_ms)
            state.context_stats.intent = str(getattr(res.task, "intent", ""))
            if res.source == "LLM":
                brief = str(getattr(getattr(res, "task", None), "enriched_brief", "") or "").strip()
                if brief:
                    preview = safe_text(" ".join(brief.split()))
                    if len(preview) > 220:
                        preview = preview[:217].rstrip() + "..."
                    state.transcript.append(TranscriptBlock(
                        f"ctx-{len(state.transcript)+1}",
                        "context",
                        f"◐ Contexto (brief): {preview}",
                    ))
            elif res.source == "FALLBACK":
                reason_str = f" ({res.fallback_reason})" if res.fallback_reason else ""
                state.transcript.append(TranscriptBlock(
                    f"ctx-{len(state.transcript)+1}",
                    "context",
                    f"◐ Contexto: filtro semântico em fallback{reason_str} — usando heurística determinística",
                    status="warning",
                ))
    elif isinstance(event, ContextResolved):
        state.context_stats.resolved_count = event.resolved_count
    elif isinstance(event, ContextBuildCompleted):
        cs = state.context_stats
        cs.index_state = event.index_state
        cs.index_generation = event.index_generation
        cs.selected_count = event.selected_count
        cs.rejected_count = event.rejected_count
        cs.context_tokens = event.total_tokens
        cs.coverage = event.coverage
        cs.degraded = event.degraded
        cs.duration_ms = event.duration_ms
        cs.index_scanned = event.index_scanned
        cs.index_updated = event.index_updated
        cs.index_deleted = event.index_deleted
        cs.partial_reason = event.partial_reason
        
        core_task = next((t for t in state.active_tasks if t.id == "core" or t.kind == "core_agent"), None)
        if core_task:
            total_cand = event.selected_count + event.rejected_count
            core_task.summary = f"Contexto: {event.selected_count}/{total_cand} candidatos, cobertura {event.coverage:.0%}"
            
        if event.index_state in ("PARTIAL", "DEGRADED") or (event.degraded and event.partial_reason):
            detail = f"◐ Contexto: índice {event.index_state or 'DEGRADADO'} (gen {event.index_generation}), " \
                     f"selecionados {event.selected_count}, rejeitados {event.rejected_count}, " \
                     f"cobertura {event.coverage:.0%}"
            if event.partial_reason:
                detail += f" — motivo: {event.partial_reason}"
            state.transcript.append(TranscriptBlock(
                f"ctx-{len(state.transcript)+1}",
                "context",
                detail,
                status="error" if event.degraded or event.index_state == "DEGRADED" else "warning",
            ))


def handle_child_agent_events(state: UIState, event: object) -> None:
    if isinstance(event, ChildAgentSpawned):
        state.upsert_child_task(event.child_id, event.name, "pending", summary=event.task[:80], progress=0)
        state.append_message("system", f"🤖 [SUBAGENTE INICIADO] '{event.name}' (ID: {event.child_id})\n  ↳ Tarefa: {event.task[:100]}")
        state.add_toast(f"🤖 Subagente '{event.name}' iniciado")
    elif isinstance(event, ChildAgentProgress):
        state.upsert_child_task(event.child_id, event.child_id, event.status.lower(), summary=event.summary, progress=event.progress)
    elif isinstance(event, ChildAgentFinished):
        status_str = "done" if event.status == "COMPLETED" else "error"
        summary_str = "Concluído com sucesso" if status_str == "done" else (event.error or "Falha no agente filho")
        state.upsert_child_task(event.child_id, event.child_id, status_str, summary=summary_str, progress=100)
        if status_str == "done":
            state.append_message("system", f"✔ [SUBAGENTE CONCLUÍDO] '{event.child_id}' finalizado com sucesso.")
            state.add_toast(f"✔ Subagente '{event.child_id}' concluído!")
        else:
            state.append_message("error", f"✖ [SUBAGENTE FALHOU] '{event.child_id}' falhou: {event.error}")
            state.add_toast(f"✖ Subagente '{event.child_id}' falhou!", persistent=True)


def handle_terminal_events(state: UIState, event: object) -> None:
    current_assistant_block = next(
        (block for block in reversed(state.transcript) if block.kind == "assistant" and block.status == "streaming"),
        None,
    )
    state.is_thinking = False
    state.is_executing_tool = False
    state.active_tool_name = None
    state.active_turn_id = None
    state.contract_phase = ""
    state.contract_attempt = 0
    state.contract_max_attempts = 0
    state.contract_phase_started_at = 0.0

    now = time.time()
    for block in state.transcript:
        if block.status in ("running", "streaming", "waiting_approval"):
            elapsed = max(0.1, now - block.started_at) if block.started_at else 0.1
            block.duration_ms = int(elapsed * 1000)
            if block.kind == "assistant":
                block.status = "done"
            elif block.metadata.get("contract_phase"):
                block.status = "done"
                block.text += f" ({int(elapsed)}s)"
            elif block.kind == "thought":
                block.status = "done"
                block.text = f"▸ Pensou por {elapsed:.0f}s"
            elif block.kind == "tool":
                clean_text = block.text.replace(" ⏸ (aguardando aprovação)", "").replace(" ⏸", "").strip()
                if isinstance(event, TurnCompleted):
                    block.status = "done"
                    if not any(clean_text.endswith(g) for g in ("✔", "✖", "∅", "⏸")):
                        clean_text = f"{clean_text} ({elapsed:.1f}s) ✔"
                elif isinstance(event, TurnFailed):
                    if getattr(event, "recoverable", False):
                        block.status = "done"
                        if not any(clean_text.endswith(g) for g in ("✔", "✖", "∅", "⏸")):
                            clean_text = f"{clean_text} ({elapsed:.1f}s) ✔"
                    else:
                        block.status = "error"
                        if not any(clean_text.endswith(g) for g in ("✔", "✖", "∅", "⏸")):
                            clean_text = f"{clean_text} ({elapsed:.1f}s) ✖"
                elif isinstance(event, TurnCancelled):
                    block.status = "cancelled"
                    if not any(clean_text.endswith(g) for g in ("✔", "✖", "∅", "⏸")):
                        clean_text = f"{clean_text} ({elapsed:.1f}s) ∅"
                else:  # TurnBlocked or other
                    block.status = "done"
                    if not any(clean_text.endswith(g) for g in ("✔", "✖", "∅", "⏸")):
                        clean_text = f"{clean_text} ({elapsed:.1f}s) ⏸"
                block.text = clean_text

    # Mark all tasks as done on completion
    for task in state.active_tasks:
        if task.status != "error" and task.status != "cancelled":
            task.status = "done"
            task.progress = 100

    if isinstance(event, TurnCompleted):
        state.status_text = "✔ COMPLETED"
        if event.response:
            response = safe_text(event.response)
            if current_assistant_block:
                if current_assistant_block.text.strip() != response.strip():
                    current_assistant_block.text = response
            else:
                state.append_message("assistant", response)

        has_child_agent = any(t.kind == "child_agent" for t in state.active_tasks)
        tool_call_count = len([b for b in state.transcript if b.kind == "tool"])
        if has_child_agent or tool_call_count >= 3:
            tok_info = f"{state.tokens_used:,}" if state.tokens_used else "0"
            saved_info = f"{state.net_saved_tokens:,}" if state.net_saved_tokens else "0"
            summary_msg = f"✔ [PROCESSO CONCLUÍDO COM SUCESSO]\n" \
                          f"  ↳ Tokens utilizados: {tok_info} | Economizados (RTK/AST): {saved_info}"
            state.append_message("system", summary_msg)
            state.add_toast("✔ Processo concluído com sucesso!")
    elif isinstance(event, TurnFailed):
        error_msg = event.error or "Erro durante o processamento"
        title, detail, hint = format_user_error(error_msg)
        hint_line = f"\n  ↳ Dica: {hint}" if hint else ""
        if getattr(event, "recoverable", False):
            state.status_text = "↻ RECOVERABLE"
            state.pending_recovery = {
                "turn_id": getattr(event, "turn_id", "") or "",
                "conversation_id": getattr(event, "conversation_id", "") or state.active_conversation_id or "",
                "recovery_action": getattr(event, "recovery_action", "") or "continue",
            }
            state.append_message(
                "error",
                f"↻ [{title}]\n"
                f"  ↳ Causa: {detail}{hint_line}\n"
                "  ↳ Sessão preservada; escolha Continuar [c] ou Tentar novamente [r]."
            )
            state.add_toast(f"↻ {title} — sessão preservada.", persistent=True)
        else:
            state.pending_recovery = None
            state.status_text = "✖ FAILED"
            state.append_message("error", f"✖ [{title}]\n  ↳ Causa: {detail}{hint_line}")
            state.add_toast("✖ Falha. Veja o erro completo no histórico.", persistent=True)
    elif isinstance(event, TurnCancelled):
        state.pending_recovery = None
        state.active_tasks = []
        state.status_text = "∅ CANCELLED"
        reason = event.reason or "Cancelado pelo usuário"
        state.append_message("system", f"∅ [PROCESSO CANCELADO]\n  ↳ Motivo: {reason}")
        state.add_toast(reason or "Processo cancelado")
    else:
        state.status_text = "BLOCKED"
        reason = getattr(event, "reason", "Bloqueado por política ou aguardando confirmação")
        state.append_message("warning", f"⚠️ [PROCESSO PAUSADO]\n  ↳ Motivo: {reason}")
        state.add_toast(reason, persistent=True)
