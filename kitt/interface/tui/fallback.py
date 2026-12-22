from __future__ import annotations

import asyncio
import queue
import sys
import threading

from kitt import __version__
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_events import (
    ApprovalRequired,
    ContractProgress,
    TextDelta,
    ToolStarted,
    TurnBlocked,
    TurnCancelled,
    TurnCompleted,
    TurnFailed,
)
from kitt.interface.tui.approval_scope import (
    PROJECT_PREPARE, external_write_path, is_external_write, project_prepare_details,
)
from kitt.interface.tui.commands import CommandRegistry
from kitt.interface.tui.state import format_user_error


def _approval_prompt(event: ApprovalRequired) -> str:
    if is_external_write(event.tool_name):
        return (
            "\nExternal file write: " + external_write_path(event.args) +
            "\nAllow future writes to this exact file from this workspace? (y/N): "
        )
    if event.tool_name == PROJECT_PREPARE:
        details = project_prepare_details(event.args)
        if not details:
            return "\nDados da preparação incompletos; solicitação negada.\n"
        return "\n" + "\n".join(details) + "\nPermitir rede somente nesta preparação? (y/N): "
    return f"\nApproval required: {event.tool_name} [{event.action_hash[:8]}] (y/N): "


async def _read_approval(event: ApprovalRequired, write, readline, *, terminal: bool) -> bool:
    if event.tool_name == PROJECT_PREPARE and not terminal:
        write("\nPreparação com rede negada. Abra um terminal interativo para autorizar uma vez.\n")
        return False
    write(_approval_prompt(event))
    if event.tool_name == PROJECT_PREPARE and not project_prepare_details(event.args):
        return False
    return (await asyncio.to_thread(readline)).strip().lower() in {"y", "yes"}


def _format_plain_error(raw_error: object) -> str:
    title, detail, hint = format_user_error(raw_error)
    msg = f"\n✖ [{title}] {detail}"
    if hint:
        msg += f"\n  Dica: {hint}"
    return msg


async def _stream_iterator(iterator):
    event_queue: queue.Queue = queue.Queue(maxsize=64)
    sentinel = object()

    def produce():
        try:
            for item in iterator:
                event_queue.put(item)
        finally:
            event_queue.put(sentinel)

    threading.Thread(target=produce, daemon=True).start()
    while True:
        try:
            item = event_queue.get_nowait()
        except queue.Empty:
            await asyncio.sleep(0.01)
            continue
        if item is sentinel:
            break
        yield item


def _write_final_response(write, streamed: str, response: str) -> str:
    if not response:
        return streamed
    if not streamed:
        write(response)
    elif response.startswith(streamed):
        write(response[len(streamed):])
    elif response.strip() != streamed.strip():
        write("\n" + response)
    return response


def _daemon_authoritative(runtime) -> bool:
    config = getattr(runtime, "config", None)
    return bool(
        config
        and getattr(config, "daemon_enabled", False)
        and getattr(config, "history_enabled", False)
        and getattr(config, "persistence_enabled", False)
    )


def _contract_progress_text(event: ContractProgress) -> str:
    phases = {"generating": "planning", "checking": "checking plan", "revising": "revising plan", "rejected": "plan rejected"}
    phase = phases.get(event.phase)
    return f"\n[contract] {phase} {event.attempt}/{event.max_attempts}\n" if phase else ""


async def _run_daemon_turn(runtime, prompt: str, write, *, readline=None, terminal: bool = False) -> bool:
    """Run one turn through the daemon and return True when it failed/blocked."""
    from kitt.interface.tui.event_bridge import TurnEventBridge

    conversation = runtime.history.get_or_create_active()
    event_queue: asyncio.Queue = asyncio.Queue()
    bridge = TurnEventBridge(runtime, event_queue.put_nowait, lambda: None)
    full_response = ""
    failed = False
    try:
        # Attach first and discard replayed historical UI events. This helper is
        # for one new foreground turn; old terminal events must not terminate it.
        if not await bridge.ensure_daemon(conversation["id"]):
            raise RuntimeError("Unable to connect to KITT daemon")
        while not event_queue.empty():
            try:
                event_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        await bridge.start(
            prompt,
            conversation["id"],
            no_history=not runtime.config.history_enabled,
        )
        while True:
            event = await event_queue.get()
            if isinstance(event, ContractProgress):
                write(_contract_progress_text(event))
            elif isinstance(event, TextDelta):
                write(event.delta)
                full_response += event.delta
            elif isinstance(event, ToolStarted):
                write(f"\n[Tool: {event.tool_name}]\n")
            elif isinstance(event, ApprovalRequired):
                if readline is None:
                    write("\nApproval required; request denied in non-interactive mode.\n")
                    await bridge.resolve_approval(event.approval_request_id, False)
                    failed = True
                else:
                    await bridge.resolve_approval(
                        event.approval_request_id,
                        await _read_approval(event, write, readline, terminal=terminal),
                    )
            elif isinstance(event, TurnCompleted):
                full_response = _write_final_response(write, full_response, event.response)
                break
            elif isinstance(event, TurnFailed):
                write(_format_plain_error(event.error))
                failed = True
                break
            elif isinstance(event, TurnBlocked):
                write(f"\nBlocked: {event.reason}")
                failed = True
                break
            elif isinstance(event, TurnCancelled):
                write(f"\nCancelled: {event.reason}")
                failed = True
                break
    finally:
        await bridge.shutdown()
    return failed


class PlainLineUI:
    """Standard-library fallback. No prompt_toolkit import or alternate screen."""

    def __init__(
        self,
        runtime,
        reason: str | None = None,
        input_stream=None,
        output_stream=None,
        no_animation: bool = False,
    ):
        self.runtime = runtime
        self.reason = reason
        self.no_animation = no_animation
        self.input = input_stream or sys.stdin
        self.output = output_stream or sys.stdout
        self.commands = CommandRegistry()
        self._shutdown = False

    def _write(self, text: str) -> None:
        self.output.write(text)
        self.output.flush()

    def print_banner(self) -> None:
        scanner = "\033[1;31m  ┌─────────────────────────────────────────────────────────────────────────────┐\n  │  \033[1;91m[ ░▒▓████████████████████████████████████████████████████████████████▓▒░ ]\033[1;31m  │\n  └─────────────────────────────────────────────────────────────────────────────┘\033[0m\n"
        art = "\033[1;31m   ██╗  ██╗    ██╗    ████████╗   ████████╗\n   ██║ ██╔╝    ██║    ╚══██╔══╝   ╚══██╔══╝\n   █████╔╝     ██║       ██║         ██║   \n   ██╔═██╗     ██║       ██║         ██║   \n   ██║  ██╗    ██║       ██║         ██║   \n   ╚═╝  ╚═╝    ╚═╝       ╚═╝         ╚═╝   \033[0m\n"
        title = f"  \033[1;37mK.I.T.T.\033[0m — \033[1;36mKnowledge & Inference Task Tool\033[0m \033[90mv{__version__} • SYSTEM ONLINE\033[0m\n"
        is_tty = getattr(self.output, "isatty", lambda: False)()
        if is_tty:
            self._write(scanner + art + title)
        else:
            self._write(f"K.I.T.T. Agent CLI v{__version__} — SYSTEM ONLINE\n")
        if self.reason:
            self._write(f"TUI unavailable: {self.reason}. Using plain mode.\n")
        self._write(f"Workspace: {self.runtime.canonical_root}\nType /help or /quit.\n\n")

    async def _readline(self) -> str:
        self._write("kitt>: ")
        return await asyncio.to_thread(self.input.readline)

    async def run_async(self) -> int:
        self.print_banner()
        while not self._shutdown:
            line = await self._readline()
            if not line:
                break
            text = line.strip()
            if not text:
                continue
            if text in {"/quit", "/exit"}:
                break
            if text == "/help":
                self._write("\n".join(f"{c.aliases[0]} - {c.description}" for c in self.commands.commands.values()) + "\n")
                continue
            if text == "/verify-full" or text == "/verify" or text.startswith("/verify-full ") or text.startswith("/verify "):
                from kitt.interface.tui.verification_commands import apply_verification_mode
                arg = text.partition(" ")[2].strip()
                self._write(apply_verification_mode(self.runtime, arg) + "\n")
                continue
            if text in {"/restart-reverse-proxy", "/stop-reverse-proxy"}:
                from kitt.interface.tui.reverse_proxy_commands import manage_reverse_proxy
                try:
                    message = await asyncio.to_thread(
                        manage_reverse_proxy, text == "/restart-reverse-proxy"
                    )
                except RuntimeError as error:
                    message = f"Falha ao controlar KITT Reverse Proxy: {error}"
                self._write(message + "\n")
                continue
            if text == "/gain" or text.startswith("/gain "):
                from kitt.metrics.gain_report import render_gain

                self.runtime.metrics.flush()
                conversation = self.runtime.history.get_or_create_active()
                arg = text.partition(" ")[2].strip()
                self._write(render_gain(self.runtime.history.repo, conversation["id"], arg) + "\n")
                continue
            if (
                text == "/contract-status"
                or text.startswith("/contract-status ")
                or text.startswith("/contract-resume ")
                or text.startswith("/contract ")
            ):
                await self._handle_contract_command(text)
                continue
            await self.run_turn(text)
        return 0

    async def _handle_contract_command(self, text: str) -> None:
        import shlex

        from kitt.goals.contract_commands import (
            create_planned_contract,
            render_contract,
            resume_contract,
        )

        if _daemon_authoritative(self.runtime):
            self._write(
                "Contract commands require the local runtime to own GoalScheduler; "
                "the resident daemon is authoritative in this session.\n"
            )
            return

        conversation = self.runtime.history.get_or_create_active()
        name, _, arg = text.partition(" ")
        arg = arg.strip()
        if name == "/contract-status":
            goal_id = arg
            if not goal_id:
                latest = self.runtime.goals.latest_contract(conversation["id"])
                goal_id = latest.id if latest else ""
            self._write(
                (render_contract(self.runtime, goal_id) if goal_id else "No contract found.")
                + "\n"
            )
            return

        if name == "/contract-resume":
            if not arg:
                self._write("Usage: /contract-resume <id>\n")
                return
            try:
                goal = await asyncio.to_thread(
                    resume_contract,
                    self.runtime,
                    arg,
                    conversation_id=conversation["id"],
                )
            except Exception as exc:
                self._write(f"Contract resume failed: {exc}\n")
                return
            self._write(
                (render_contract(self.runtime, goal.id) if goal else "Contract not found.")
                + "\n"
            )
            return

        try:
            tokens = shlex.split(arg)
        except ValueError as exc:
            self._write(f"Invalid /contract syntax: {exc}\n")
            return
        allow = None
        if tokens[:1] == ["--allow"]:
            if len(tokens) < 3:
                self._write("Usage: /contract [--allow write,run] <prompt>\n")
                return
            allow = tokens[1]
            tokens = tokens[2:]
        objective = " ".join(tokens).strip()
        if not objective:
            self._write("Usage: /contract [--allow write,run] <prompt>\n")
            return
        try:
            goal, _ = await asyncio.to_thread(
                create_planned_contract,
                self.runtime,
                conversation_id=conversation["id"],
                objective=objective,
                allow=allow,
                start_paused=True,
            )
        except Exception as exc:
            self._write(f"Contract planning failed: {exc}\n")
            return
        self._write(
            render_contract(self.runtime, goal.id)
            + f"\n\nReview the contract, then start it with /contract-resume {goal.id}\n"
        )

    async def run_turn(self, prompt: str) -> None:
        terminal = all(getattr(stream, "isatty", lambda: False)() for stream in (self.input, self.output))
        if _daemon_authoritative(self.runtime):
            await _run_daemon_turn(
                self.runtime,
                prompt,
                self._write,
                readline=self.input.readline,
                terminal=terminal,
            )
            self._write("\n")
            return

        conversation = self.runtime.history.get_or_create_active()
        command = TurnCommand(
            conversation_id=conversation["id"],
            prompt=prompt,
            no_history=not self.runtime.config.history_enabled,
        )
        if command.mode == "auto" and not command.no_history:
            from kitt.goals.auto_contract import iter_automatic_contract

            iterator = iter_automatic_contract(self.runtime, command)
        else:
            iterator = self.runtime.processor.run_turn(command)
        full_response = ""
        async for event in _stream_iterator(iterator):
            if isinstance(event, ContractProgress):
                self._write(_contract_progress_text(event))
            elif isinstance(event, TextDelta):
                self._write(event.delta)
                full_response += event.delta
            elif isinstance(event, ToolStarted):
                self._write(f"\n[Tool: {event.tool_name}]\n")
            elif isinstance(event, ApprovalRequired):
                if await _read_approval(event, self._write, self.input.readline, terminal=terminal):
                    grant = self.runtime.approval.issue_grant(
                        event.turn_id,
                        conversation["id"],
                        event.workspace_id,
                        event.action_hash,
                        approval_id=event.approval_request_id,
                    )
                    from kitt.goals.auto_contract import goal_id_for_pending_turn, resolve_goal_approval

                    if goal_id_for_pending_turn(self.runtime, event.turn_id):
                        resolution = await asyncio.to_thread(resolve_goal_approval, self.runtime, grant)
                        if not resolution.success:
                            self._write(f"\nError: {resolution.error}")
                        continue
                    resumed_iterator = self.runtime.processor.continue_turn(event.turn_id, grant)
                    async for resumed in _stream_iterator(resumed_iterator):
                        if isinstance(resumed, TextDelta):
                            self._write(resumed.delta)
                            full_response += resumed.delta
                        elif isinstance(resumed, TurnCompleted):
                            full_response = _write_final_response(self._write, full_response, resumed.response)
                        elif isinstance(resumed, TurnFailed):
                            self._write(_format_plain_error(resumed.error))
                else:
                    for _ in self.runtime.processor.cancel_turn(
                        event.turn_id,
                        "Approval denied",
                        conversation_id=conversation["id"],
                    ):
                        pass
            elif isinstance(event, TurnCompleted):
                full_response = _write_final_response(self._write, full_response, event.response)
            elif isinstance(event, TurnFailed):
                self._write(_format_plain_error(event.error))
        self._write("\n")

    async def shutdown(self) -> None:
        self._shutdown = True


class HeadlessUI:
    def __init__(self, runtime, prompt: str, output_stream=None):
        self.runtime, self.prompt, self.output = runtime, prompt, output_stream or sys.stdout

    async def run_async(self) -> int:
        def write(text: str) -> None:
            self.output.write(text)
            self.output.flush()

        if _daemon_authoritative(self.runtime):
            return 1 if await _run_daemon_turn(self.runtime, self.prompt, write) else 0

        conversation = self.runtime.history.get_or_create_active()
        command = TurnCommand(
            conversation_id=conversation["id"],
            prompt=self.prompt,
            no_history=not self.runtime.config.history_enabled,
        )
        failed = False
        full_response = ""
        if command.mode == "auto" and not command.no_history:
            from kitt.goals.auto_contract import iter_automatic_contract

            iterator = iter_automatic_contract(self.runtime, command)
        else:
            iterator = self.runtime.processor.run_turn(command)
        async for event in _stream_iterator(iterator):
            if isinstance(event, ContractProgress):
                write(_contract_progress_text(event))
            elif isinstance(event, ToolStarted):
                write(f"\n[Tool: {event.tool_name}]\n")
            elif isinstance(event, TextDelta):
                write(event.delta)
                full_response += event.delta
            elif isinstance(event, TurnCompleted):
                full_response = _write_final_response(write, full_response, event.response)
            elif isinstance(event, TurnFailed):
                write(_format_plain_error(event.error).lstrip("\n") + "\n")
                failed = True
            elif isinstance(event, TurnBlocked):
                write(f"Blocked: {event.reason}\n")
                failed = True
            elif isinstance(event, ApprovalRequired):
                write("Approval required; rerun interactively.\n")
                failed = True
        return 1 if failed else 0

    async def shutdown(self) -> None:
        pass
