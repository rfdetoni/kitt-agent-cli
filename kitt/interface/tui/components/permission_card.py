from textwrap import wrap

from kitt.interface.tui.theme import DEFAULT_THEME
from kitt.interface.tui.state import UIState
from kitt.interface.tui.approval_scope import (
    PROJECT_PREPARE, external_write_path, is_external_write, project_prepare_details,
)


class PermissionCardComponent:
    ACTIONS = (
        ("once", "Permitir uma vez", "A/Y"),
        ("always_session", "Sempre nesta sessão", "s"),
        ("allow_all", "Allow-all neste workspace (todas as ferramentas)", "G"),
        ("always_workspace", "Sempre esta ferramenta no workspace", "w"),
        ("deny", "Negar", "n"),
        ("deny_all", "Negar todas", "N"),
    )

    EXTERNAL_WRITE_ACTIONS = (
        ("once", "Permitir escrita neste arquivo a partir de agora", "A/Y"),
        ("deny", "Negar", "n"),
    )

    PROJECT_PREPARE_ACTIONS = (
        ("once", "Permitir uma vez a preparação com rede", "A/Y"),
        ("deny", "Negar", "n"),
    )

    @classmethod
    def actions_for(cls, request: dict | None):
        if request and is_external_write(request.get("tool_name")):
            return cls.EXTERNAL_WRITE_ACTIONS
        if request and request.get("tool_name") == PROJECT_PREPARE:
            actions = cls.PROJECT_PREPARE_ACTIONS
            return actions if project_prepare_details(request.get("args")) else actions[1:]
        return cls.ACTIONS

    @classmethod
    def action_for_key(cls, request: dict | None, key: str) -> str | None:
        # The same table drives the visible choices and keyboard handling.
        # n/N intentionally distinguish deny-one from deny-all.
        for action, _, shortcut in cls.actions_for(request):
            if any(
                key == part if part in {"n", "N"} else key.casefold() == part.casefold()
                for part in shortcut.split("/")
            ):
                return action
        return None

    def render(self, state: UIState, width: int = 88, selected_action: int = -1, *, submitting: bool = False) -> str:
        t = DEFAULT_THEME
        pending = state.pending_approvals
        if not pending and state.pending_approval:
            pending = [state.pending_approval]
        if not pending:
            return t.format_muted(" APPROVAL REQUIRED / APROVAÇÃO: Nenhuma solicitação pendente.")

        req = pending[0]
        queue_note = f" (1 de {len(pending)} na fila)" if len(pending) > 1 else ""
        tool_name = req.get("tool_name", "Desconhecido")
        args = req.get("args", {})
        affected_paths = req.get("affected_paths", [])
        diff_preview = req.get("diff_preview", "")
        # Risk classification
        external_write = is_external_write(tool_name)
        project_prepare = tool_name == PROJECT_PREPARE
        if external_write:
            risk_label = "Escrita fora do workspace"
        elif project_prepare:
            risk_label = "Download de dependências com rede"
        elif tool_name in ("apply_patch", "write_file", "delete_file", "replace_file_content", "patch.apply"):
            risk_label = "Modificação de arquivos no workspace"
        elif tool_name in ("run_command", "bash", "execute_command", "process.run"):
            risk_label = "Execução de comando de terminal"
        else:
            risk_label = "Chamada de ferramenta do sistema"

        status = " Enviando decisão…" if submitting else " Aguardando sua decisão (sem timeout)."
        if not submitting and getattr(state, "status_text", "") == "ERROR":
            status = " Decisão não confirmada. Tente novamente."
        if not submitting and getattr(state, "approval_feedback", ""):
            status = " " + state.approval_feedback
        lines = [
            t.format_primary(f" APROVAÇÃO NECESSÁRIA{queue_note}"),
            status,
            " A/Y: aprovar somente a opção exibida; n: negar." if any(
                action == "once" for action, _, _ in self.actions_for(req)
            ) else " n: negar.",
            f"│ Ferramenta: {tool_name:<28} │",
            f"│ Risco     : {risk_label:<28} │",
        ]
        if external_write:
            lines.append("│ Autorização permanente para este arquivo, no workspace atual:")
            lines.extend(f"│ {part}" for part in wrap(external_write_path(args), max(12, width - 4)))
        elif project_prepare:
            details = project_prepare_details(args)
            for detail in details or ("Dados da preparação incompletos. A ação só pode ser negada.",):
                lines.extend(f"│ {part}" for part in wrap(detail, max(12, width - 4)))
        elif affected_paths:
            lines.append(f"│ Arquivos  : {', '.join(affected_paths)[:60]:<60} │")
        if not external_write and not project_prepare:
            if diff_preview:
                lines.append(t.format_muted("│ ---- diff prévio ----"))
                for dl in diff_preview.splitlines()[:60]:
                    lines.append(f"│ {dl[:width-4]}")
            elif tool_name in ("run_command", "bash", "execute_command", "process.run") and isinstance(args, dict) and ("command" in args or "cmd" in args):
                cmd_str = args.get("command", args.get("cmd", ""))
                lines.append(f"│ Comando   : {str(cmd_str)[:60]:<60} │")
            else:
                lines.append(f"│ Args      : {str(args)[:60]:<60} │")

        lines.append(t.format_primary("└" + "─" * (width - 2) + "┘"))
        lines.append(" Menu de aprovação [↑↓/Tab navegar, Enter confirmar]:")
        for index, (_, label, shortcut) in enumerate(self.actions_for(req)):
            cursor = ">" if index == selected_action else " "
            lines.append(f" {cursor} [{shortcut}] {label}")
        return "\n".join(lines)
