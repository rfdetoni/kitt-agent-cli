from __future__ import annotations

import json
import logging
import time
import uuid
from pathlib import Path

from kitt.core.tool_approval import concrete_approval_action
from kitt.core.turn_events import ApprovalRequired
from kitt.security.capabilities import ALL_CAPABILITIES
from kitt.security.context import ExecutionSecurityContext
from kitt.interface.tui.event_bridge import TurnEventBridge
from kitt.integrations.git import read_git_branch_name
from kitt.interface.tui.overlay_models import SessionPickerModel, TimelineModel
from kitt.interface.tui.state import safe_text
from kitt.interface.tui.approval_scope import PROJECT_PREPARE, is_external_write, project_prepare_details

logger = logging.getLogger(__name__)

def _show_result(ui, text: str) -> None:
    ui.state.route = "session"
    ui.state.append_message("system", safe_text(text)[:12000])
    if ui.application:
        if not ui.state.active_overlay:
            try:
                ui.application.layout.focus(ui.prompt_control)
            except Exception:
                pass
        ui.application.invalidate()


async def _show_history(ui, search: str = "") -> None:
    conversations = await ui._run_blocking(ui.runtime.history.list_history, 20, 0, search or None)
    active = ui.runtime.history.active_conversation
    active_id = active.get("id") if active else None
    ui._show_result("\n".join(
        f"{'*' if c['id'] == active_id else ' '} {idx}. {c['id'][:8]} | {c['title']}"
        for idx, c in enumerate(conversations, 1)
    ) or "No conversations.")


async def _show_active_history(ui) -> None:
    conversation = ui.runtime.history.get_or_create_active()
    messages = await ui._run_blocking(ui.runtime.history.repo.get_messages_for_conversation, conversation["id"])
    ui._show_result("\n\n".join(f"{message['role'].upper()}: {message['content']}" for message in messages) or "No messages in active conversation.")


async def _load_conversation(ui, conversation: dict) -> bool:
    if ui.state.status_text in {"STREAMING", "THINKING", "PROCESSING"}:
        ui.state.add_toast("Cannot switch conversation while a turn is active.")
        return False
    conv_id = str(conversation.get("id", ""))
    if not conv_id:
        return False
    if ui.bridge and ui.bridge.daemon_mode:
        ok = await ui.bridge.attach(conv_id)
        if not ok:
            ui.state.add_toast(f"Failed to attach daemon to session '{conversation.get('title', conv_id)}'")
            return False
    messages = await ui._run_blocking(ui.runtime.history.repo.get_messages_for_conversation, conv_id)
    ui.state.active_conversation_id = conv_id
    ui.state.pending_recovery = None
    ui.state.route = "session"
    ui.state.transcript.clear()
    for message in messages[-500:]:
        ui.state.append_message(message.get("role", "system"), message.get("content", ""))
    return True


def _direct_user_security_context(
    ui,
    conversation_id: str,
    turn_id: str,
) -> ExecutionSecurityContext:
    return ExecutionSecurityContext.create_user_context(
        workspace_id=ui.runtime.workspace_id,
        conversation_id=conversation_id,
        turn_id=turn_id,
        capabilities=ALL_CAPABILITIES,
    )


async def _execute_direct_tool(ui, tool_name: str, args: dict) -> None:
    conversation = ui.runtime.history.get_or_create_active()
    ui.state.active_conversation_id = conversation["id"]
    if await ui._ensure_daemon_management():
        try:
            response = await ui.bridge.execute_direct_tool(tool_name, args)
        except Exception as exc:
            ui._show_result(f"Error: {exc}")
            return
        if response.get("requires_approval"):
            # ApprovalRequired is journaled and delivered by daemon exactly once.
            ui.state.status_text = "APPROVAL"
            return
        ui._show_result(
            str(response.get("output") or "")
            if response.get("success", False)
            else f"Error: {response.get('error') or response.get('output') or 'tool failed'}"
        )
        return

    turn_id = f"ui-{uuid.uuid4().hex[:12]}"
    workspace_id = ui.runtime.workspace_id
    security_context = _direct_user_security_context(
        ui,
        conversation["id"],
        turn_id,
    )
    result = await ui._run_blocking(
        ui.runtime.registry.execute_tool,
        tool_name,
        args,
        turn_id,
        conversation["id"],
        workspace_id,
        None,
        None,
        None,
        "USER",
        security_context,
    )
    if result.requires_approval:
        action, payload, resume_tool, resume_args = concrete_approval_action(result.metadata or {}, tool_name, args)
        action_hash = ui.runtime.policy.generate_action_hash(action, payload)
        approval_id = f"req_{turn_id}_{action_hash[:8]}"
        ui.runtime.approval.register_request(
            turn_id, conversation["id"], workspace_id, action_hash, approval_id, tool_name=action,
            summary=f"{action}: {safe_text(payload.get('path', ''))}",
        )
        ui._on_event(ApprovalRequired(
            turn_id=turn_id, conversation_id=conversation["id"], tool_name=action, args=payload, action_hash=action_hash,
            approval_request_id=approval_id,
            workspace_id=workspace_id,
            executable_identity=(
                f"{security_context.principal_type}:"
                f"{security_context.principal_id}"
            ),
        ))
        pending = next((item for item in ui.state.pending_approvals if item["approval_id"] == approval_id), None)
        if pending:
            pending["direct_tool"] = (resume_tool, resume_args)
        return
    ui._show_result(result.output if result.success else f"Error: {result.error or result.output}")


async def _recover_model_turn(ui, action: str = "continue") -> None:
    pending = ui.state.pending_recovery
    if not pending:
        return
    if ui.state.is_thinking or (ui.bridge and ui.bridge.is_active):
        ui.state.add_toast("Já existe uma execução em andamento.", duration=2.0)
        return

    action = "retry" if str(action).lower() == "retry" else "continue"
    conversation_id = str(
        pending.get("conversation_id")
        or ui.state.active_conversation_id
        or ""
    )
    if not conversation_id:
        conversation = ui.runtime.history.get_or_create_active()
        conversation_id = str(conversation["id"])

    # Keep the recovery instruction narrow and continuation-safe. The provider
    # session already owns the prior model/tool round trips; do not replay the
    # original task or any completed mutation.
    if action == "retry":
        prompt = (
            "Retry only the last incomplete model step using the current conversation state. "
            "Do not repeat any tool call or mutation that already succeeded. "
            "Return a valid next action and continue the task."
        )
        label = "Tentando novamente a última resposta do modelo…"
    else:
        prompt = (
            "Continue from the last valid state in this same conversation. "
            "Do not repeat completed tool calls or mutations. "
            "Resume only the incomplete step and continue until the task is complete."
        )
        label = "Continuando da última etapa válida…"

    ui.state.pending_recovery = None
    ui.state.clear_toasts()
    ui.state.append_message("system", f"↻ {label}")
    ui.state.status_text = "RECOVERING"
    mode = (
        "plan"
        if (ui.state.planning_mode or ui.state.turn_mode == "plan")
        else ("ask" if ui.state.turn_mode == "ask" else "resume")
    )
    try:
        await ui.bridge.start(
            prompt,
            conversation_id,
            explicit_files=set(ui.explicit_files),
            no_history=not ui.runtime.config.history_enabled,
            mode=mode,
        )
    except Exception as exc:
        ui.state.pending_recovery = pending
        ui.state.status_text = "↻ RECOVERABLE"
        ui.state.add_toast(f"Falha ao retomar: {exc}", persistent=True)
    if ui.application:
        ui.application.invalidate()


async def _switch_workspace(ui, raw_path: str) -> None:
    target = Path(raw_path).expanduser().resolve()
    if ui.state.is_thinking:
        ui._show_result("Cannot switch workspace while a turn is running.")
        return
    if not target.is_dir():
        ui._show_result(f"Directory not found: {raw_path}")
        return
    try:
        new_runtime = await ui.runtime.aswitch_workspace(str(target))
    except Exception as exc:
        ui._show_result(f"Workspace switch failed: {exc}")
        return
    ui.runtime = new_runtime
    ui.state.workspace_path = str(new_runtime.canonical_root)
    ui.state.workspace_name = new_runtime.canonical_root.name or str(new_runtime.canonical_root)
    ui.state.current_branch = read_git_branch_name(new_runtime.canonical_root)
    ui.state.active_conversation_id = None
    ui.state.transcript.clear()
    ui.explicit_files.clear()
    ui._init_models_from_runtime()
    ui.session_picker_model = SessionPickerModel(new_runtime)
    ui.timeline_model = TimelineModel(new_runtime)
    old_bridge = ui.bridge
    if old_bridge:
        try:
            await old_bridge.shutdown()
        except Exception:
            pass
    if ui.application:
        ui.bridge = TurnEventBridge(new_runtime, ui._on_event, ui.application.invalidate)
    ui._show_result(f"Switched workspace: {new_runtime.canonical_root}")


async def _set_reasoning_effort(ui, value: int, *, notify: bool = True) -> None:
    value = max(0, min(100, int(value)))
    if await ui._ensure_daemon_management():
        response = await ui.bridge.set_reasoning(value)
        value = max(0, min(100, int(response.get("value", value))))
    ui.state.reasoning_effort = value
    if hasattr(ui.runtime, "processor"):
        ui.runtime.processor.reasoning_effort = value
    if notify:
        blocks = int(value / 10)
        bar = "█" * blocks + "░" * (10 - blocks)
        model_name = ui.state.large_model or "execution"
        ui.state.add_toast(f"🧠 Reasoning: {value}% [{bar}] ({model_name})", duration=2.0)
    if ui.application:
        ui.application.invalidate()


async def _set_autonomy_profile(ui, preset: str, *, notify: bool = True) -> None:
    effective = preset
    if await ui._ensure_daemon_management():
        response = await ui.bridge.set_autonomy(preset)
        if not isinstance(response, dict) or response.get("status") not in (None, "ok") or response.get("error"):
            raise RuntimeError(str(response.get("error") or "Daemon rejected autonomy change"))
        effective = str(response.get("preset") or preset)
    store = getattr(ui.runtime, "autonomy_store", None)
    policy = store.set_preset(effective) if store else None
    if policy is not None and hasattr(ui.runtime.processor.registry, "policy"):
        ui.runtime.processor.registry.policy.autonomy = policy
    if notify:
        ui.state.add_toast(f"Perfil de autonomia: {effective}")
    if ui.state.active_overlay == "autonomy_control":
        ui.close_overlay()
    if ui.application:
        ui.application.invalidate()


async def _clear_remembered_approvals(ui, scope: str = "session") -> None:
    conv = ui.runtime.history.get_or_create_active()
    if await ui._ensure_daemon_management():
        result = await ui.bridge.clear_remembered(scope)
        removed = int(result.get("removed", 0))
        try:
            ui.runtime.approval.clear_remembered(
                scope=scope, conversation_id=conv["id"] if scope == "session" else None
            )
        except Exception:
            pass
    else:
        removed = ui.runtime.approval.clear_remembered(
            scope=scope, conversation_id=conv["id"] if scope == "session" else None
        )
    ui.state.add_toast(f"Regras removidas: {removed}")
    if ui.application:
        ui.application.invalidate()


async def resolve_approval(ui, mode: str | bool = "once", *, expected_id: str | None = None) -> None:
    """Serialize modal decisions and keep daemon acknowledgment as authority."""
    if getattr(ui, "_approval_in_flight", False):
        return
    pending = ui.state.pending_approval
    if not pending or (expected_id is not None and pending["approval_id"] != expected_id):
        return
    ui._approval_in_flight = True
    ui.state.approval_feedback = ""
    logger.info("approval decision requested id=%s tool=%s mode=%s",
                pending["approval_id"], pending.get("tool_name"), mode)
    if ui.application:
        ui.application.invalidate()
    try:
        await _resolve_approval_once(ui, mode)
    except Exception as exc:
        ui.state.add_toast(f"Approval failed: {exc}", persistent=True)
        ui.state.status_text = "ERROR"
    finally:
        ui._approval_in_flight = False
        logger.info("approval decision finished id=%s pending=%s status=%s",
                    pending["approval_id"],
                    any(item.get("approval_id") == pending["approval_id"] for item in ui.state.pending_approvals),
                    ui.state.status_text)
        if ui.state.pending_approval is not pending:
            ui.state.approval_feedback = ""
            ui.approval_menu_index = -1
            if ui.state.pending_approval and hasattr(ui, "permission_window"):
                ui.permission_window.vertical_scroll = 0
        if not ui.state.pending_approvals and ui.state.active_overlay == "permission":
            ui.close_overlay(cancel_pending=False)
        if ui.application:
            ui.application.invalidate()


def _require_daemon_approval_ack(response: dict, *, allow: bool) -> None:
    """Keep an approval pending unless the RPC response is successful."""
    if not isinstance(response, dict):
        raise RuntimeError("Daemon did not acknowledge approval")
    status = response.get("status")
    valid = {"ok", "success", "accepted", "approved" if allow else "denied"}
    if (
        (status is not None and str(status).lower() not in valid)
        or response.get("success") is False
        or response.get("ok") is False
        or (allow and response.get("approved") is False)
        or response.get("error")
    ):
        raise RuntimeError(str(response.get("error") or status or "Daemon rejected approval"))


def _remove_pending_approval(ui, approval_id: str) -> None:
    ui.state.pending_approvals[:] = [
        item for item in ui.state.pending_approvals if item.get("approval_id") != approval_id
    ]


async def _resolve_approval_once(ui, mode: str | bool = "once") -> None:
    pending = ui.state.pending_approval
    if not pending:
        return
    if pending.get("tool_name") == PROJECT_PREPARE:
        if mode not in {"once", "deny", True, False}:
            ui.state.add_toast("Escolha permitir a preparação uma vez ou negar.")
            return
        if (mode is True or mode == "once") and not project_prepare_details(pending.get("args")):
            ui.state.add_toast("Dados da preparação incompletos. A ação só pode ser negada.")
            return
    if is_external_write(pending.get("tool_name")) and mode not in {
        "once", "deny", "deny_all", True, False,
    }:
        ui.state.add_toast("Escolha permitir somente este arquivo ou negar.")
        return

    remember_scope = None
    allow_all = mode in {"allow_all", "allow-all"}
    if allow_all:
        allow = True
    elif mode is True or mode == "once":
        allow = True
    elif mode is False or mode == "deny":
        allow = False
    elif mode in {"always_workspace", "always", "A"}:
        allow = True
        remember_scope = "workspace"
    elif mode in {"always_session", "session", "s"}:
        allow = True
        remember_scope = "session"
    elif mode == "deny_all":
        for req in list(ui.state.pending_approvals):
            approval_id = req["approval_id"]
            if ui.bridge and ui.bridge.daemon_mode:
                acknowledgment = await ui.bridge.resolve_approval(approval_id, False)
                _require_daemon_approval_ack(acknowledgment, allow=False)
            elif not ui.runtime.approval.deny(approval_id, "Denied all in queue"):
                raise RuntimeError("Local authority did not acknowledge denial")
            _remove_pending_approval(ui, approval_id)
        if ui.bridge and ui.bridge.is_active:
            await ui.bridge.cancel("Denied all in queue")
        if ui.application:
            ui.application.invalidate()
        return
    else:
        return

    ui.state.status_text = "APPROVING" if allow else "DENYING"
    if ui.bridge and ui.bridge.daemon_mode:
        try:
            tool_name = pending.get("tool_name", "apply_patch")
            if remember_scope:
                saved = await ui.bridge.remember_approval(
                    tool_name,
                    remember_scope,
                    executable_identity=str(
                        pending.get("executable_identity") or ""
                    ),
                )
                _require_daemon_approval_ack(saved, allow=True)
                ui.state.add_toast(
                    f"Sempre permitir {tool_name} ativado para este {remember_scope}."
                )
            acknowledgment = await ui.bridge.resolve_approval(pending["approval_id"], allow)
            _require_daemon_approval_ack(acknowledgment, allow=allow)
            # Grant the pending action under its original authority snapshot;
            # only then elevate subsequent workspace actions. Reversing this
            # order invalidates the exact-action approval on resume.
            _remove_pending_approval(ui, pending["approval_id"])
            if allow_all:
                try:
                    await _set_autonomy_profile(ui, "autonomous", notify=False)
                    ui.state.add_toast("Allow-all ativo neste workspace.")
                except Exception as exc:
                    # The exact-action approval has already been consumed.
                    # Never reopen that request just because escalation failed.
                    ui.state.add_toast(f"Ação aprovada; allow-all não ativado: {exc}", persistent=True)
            ui.state.status_text = "PROCESSING" if allow else "SYSTEM ONLINE"
            if pending.get("tool_name") == PROJECT_PREPARE and acknowledgment.get("execution_status") == "running":
                ui.state.add_toast("Preparação autorizada. Baixando dependências e verificando offline.")
            if acknowledgment.get("execution_status") == "failed":
                ui.state.add_toast(
                    str(acknowledgment.get("execution_error") or "Approved action failed"),
                    persistent=True,
                )
                ui.state.status_text = "ERROR"
        except Exception as exc:
            ui.state.add_toast(f"Approval failed: {exc}", persistent=True)
            ui.state.status_text = "ERROR"
        if ui.application:
            ui.application.invalidate()
        return

    if remember_scope:
        tool_name = pending.get("tool_name", "apply_patch")
        ui.runtime.approval.remember(
            tool_name,
            "**",
            "allow",
            remember_scope,
            conversation_id=(
                pending.get("conversation_id")
                if remember_scope == "session"
                else None
            ),
            workspace_id=pending.get("workspace_id"),
            executable_identity=str(
                pending.get("executable_identity") or ""
            )
            or None,
        )
        ui.state.add_toast(f"Sempre permitir {tool_name} ativado para este {remember_scope}.")

    if allow:
        try:
            grant = ui.runtime.approval.issue_grant(
                pending["turn_id"], pending["conversation_id"], pending["workspace_id"], pending["action_hash"],
                approval_id=pending["approval_id"],
            )
            if grant is None:
                raise RuntimeError("Local authority did not acknowledge approval")
            _remove_pending_approval(ui, pending["approval_id"])
            # Local authority already issued the exact grant. Do not keep an
            # empty approval modal open while an approved build is running.
            if (pending.get("tool_name") == PROJECT_PREPARE and not ui.state.pending_approvals
                    and ui.state.active_overlay == "permission"):
                ui.close_overlay(cancel_pending=False)
                ui.state.status_text = "PROCESSING"
                ui.state.add_toast("Preparação autorizada. Baixando dependências e verificando offline.")
            if direct_tool := pending.get("direct_tool"):
                resume_tool, resume_args = direct_tool
                security_context = _direct_user_security_context(
                    ui,
                    pending["conversation_id"],
                    pending["turn_id"],
                )
                result = await ui._run_blocking(
                    ui.runtime.registry.execute_tool,
                    resume_tool,
                    resume_args,
                    pending["turn_id"],
                    pending["conversation_id"],
                    pending["workspace_id"],
                    None,
                    grant,
                    pending["approval_id"],
                    "USER",
                    security_context,
                )
                ui._show_result(result.output if result.success else f"Error: {result.error or result.output}")
                ui.state.status_text = "SYSTEM ONLINE"
            else:
                running_tool = next((b for b in reversed(ui.state.transcript) if b.kind == "tool" and b.status == "waiting_approval"), None)
                if running_tool:
                    running_tool.status = "running"
                    running_tool.started_at = time.time()
                    running_tool.text = running_tool.text.replace(" ⏸ (aguardando aprovação)", "").replace(" ⏸", "").strip()
                await ui.bridge.continue_turn(pending["turn_id"], grant)
            if allow_all:
                await _set_autonomy_profile(ui, "autonomous", notify=False)
                ui.state.add_toast("Allow-all ativo neste workspace.")
        except Exception as exc:
            logger.warning("Approved local operation failed id=%s: %s", pending["approval_id"], exc)
            ui.state.add_toast(f"Approval failed: {exc}", persistent=True)
            ui.state.status_text = "ERROR"
    else:
        if not ui.runtime.approval.deny(pending["approval_id"], "Approval denied"):
            raise RuntimeError("Local authority did not acknowledge denial")
        _remove_pending_approval(ui, pending["approval_id"])
        if pending.get("direct_tool"):
            ui._show_result("Command denied.")
            ui.state.status_text = "SYSTEM ONLINE"
        else:
            running_tool = next((b for b in reversed(ui.state.transcript) if b.kind == "tool" and b.status == "waiting_approval"), None)
            if running_tool:
                running_tool.status = "cancelled"
                clean_text = running_tool.text.replace(" ⏸ (aguardando aprovação)", "").replace(" ⏸", "").strip()
                running_tool.text = f"{clean_text} ∅"
            await ui.bridge.cancel("Approval denied")
    if ui.application:
        ui.application.invalidate()



async def _export_conversation(ui, fmt: str) -> None:
    conv = ui.runtime.history.get_active_read_only()
    if not conv:
        ui._show_result("Nenhuma conversa ativa.")
        return
    msgs = await ui._run_blocking(
        ui.runtime.history.repo.get_messages_for_conversation, conv["id"]
    )
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    if fmt == "json":
        content = json.dumps(msgs, indent=2, ensure_ascii=False)
        filename = f"kitt_export_{timestamp}.json"
    else:
        lines = ["# K.I.T.T. Conversation Export\n"]
        for m in msgs:
            role = "**User**" if m["role"] == "user" else "**K.I.T.T.**"
            lines.append(f"\n{role}:\n\n{m['content']}\n\n---")
        content = "\n".join(lines)
        filename = f"kitt_export_{timestamp}.md"
    out_path = Path(ui.state.workspace_path) / filename
    out_path.write_text(content, encoding="utf-8")
    ui._show_result(f"Exportado: {filename}")

