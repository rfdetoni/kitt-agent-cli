import asyncio
import os
import shutil
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from kitt.composition.runtime import KittRuntime
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_events import ApprovalRequired, BudgetApplied, TextDelta, TurnCancelled, TurnCompleted, TurnStarted
from kitt.interface.tui.app import KittUIApp
from kitt.interface.tui.capabilities import create_backend
from kitt.interface.tui.event_bridge import TurnEventBridge
from kitt.interface.tui.fallback import PlainLineUI
from kitt.interface.tui.state import UIState


class TestTUIBehavioralRequirements(unittest.IsolatedAsyncioTestCase):
    async def test_provider_managed_context_renders_webchat_without_local_percentage(self):
        from kitt.interface.tui.reducer import reduce_ui_event
        from kitt.interface.tui.snapshot import render_snapshot

        state = UIState()
        reduce_ui_event(state, BudgetApplied(total_input_tokens=50_000, reserved_output_tokens=0, window_size=0))
        text = KittUIApp._sidebar_text(SimpleNamespace(state=state, explicit_files=set()))
        self.assertIn("WebChat", text)
        self.assertIn("50000 tokens estimados", text)
        self.assertNotIn("100%", text)
        self.assertIn("WebChat", render_snapshot(state, 120, 30))

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.runtime = KittRuntime.build(self.tmp.name, RuntimeConfig(history_enabled=True, persistence_enabled=True))

    async def asyncTearDown(self):
        await self.runtime.aclose()
        self.tmp.cleanup()

    async def test_01_assistant_response_persisted_once(self):
        """Verify assistant response is saved to history repository exactly once upon TurnCompleted."""
        saved_messages = []

        class MockRepo:
            def save_message(self, conv_id, turn_id, role, content, token_count=0):
                saved_messages.append((conv_id, turn_id, role, content))

        class MockProcessor:
            def run_turn(self, cmd):
                yield TurnStarted(turn_id=cmd.turn_id, conversation_id=cmd.conversation_id, prompt=cmd.prompt)
                yield TextDelta(delta="Hello ")
                yield TextDelta(delta="World!")
                yield TurnCompleted(response="Hello World!")

        rt = SimpleNamespace(
            history=SimpleNamespace(repo=MockRepo()),
            processor=MockProcessor(),
        )
        events = []
        bridge = TurnEventBridge(rt, events.append, lambda: None)
        turn_id = await bridge.start("Hi", "conv-1", no_history=False, mode="ask")
        await asyncio.wait_for(bridge._consumer, 2)
        await bridge.shutdown()

        # Should save 1 user message and 1 assistant message
        user_msgs = [m for m in saved_messages if m[2] == "user"]
        assistant_msgs = [m for m in saved_messages if m[2] == "assistant"]
        self.assertEqual(len(user_msgs), 1)
        self.assertEqual(len(assistant_msgs), 1)
        self.assertEqual(assistant_msgs[0][3], "Hello World!")

    async def test_01b_final_turn_completed_response_is_persisted(self):
        """Verify final-only assistant response still gets saved by the UI bridge."""
        saved_messages = []

        class MockRepo:
            def save_message(self, conv_id, turn_id, role, content, token_count=0):
                saved_messages.append((conv_id, turn_id, role, content))

        class MockProcessor:
            def run_turn(self, cmd):
                yield TurnCompleted(response="Resposta final!")

        rt = SimpleNamespace(
            history=SimpleNamespace(repo=MockRepo()),
            processor=MockProcessor(),
        )
        events = []
        bridge = TurnEventBridge(rt, events.append, lambda: None)
        await bridge.start("Oi", "conv-2", no_history=False, mode="ask")
        await asyncio.wait_for(bridge._consumer, 2)
        await bridge.shutdown()

        assistant_msgs = [m for m in saved_messages if m[2] == "assistant"]
        self.assertEqual(len(assistant_msgs), 1)
        self.assertEqual(assistant_msgs[0][3], "Resposta final!")

    async def test_02_toast_expiration(self):
        """Verify normal toasts expire after duration while persistent toasts remain."""
        state = UIState()
        state.add_toast("Temporary", persistent=False, duration=0.05)
        state.add_toast("Persistent", persistent=True)
        self.assertEqual(len(state.active_toasts()), 2)
        await asyncio.sleep(0.08)
        active = state.active_toasts()
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0].text, "Persistent")

    async def test_session_header_shows_only_the_agent_name(self):
        with create_pipe_input() as pipe:
            ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            ui.state.route = "session"
            ui.state.large_model = "local-model"
            ui.state.planning_mode = True
            ui.state.reasoning_effort = 67
            ui.build_application()

            header = "".join(text for _, text in ui.header_control.text())
            self.assertEqual(header.strip(), "K.I.T.T.")
            await ui.shutdown()

    async def test_03_overlay_focus_stack_restoration(self):
        """Verify closing overlays restores focus in LIFO stack order."""
        with create_pipe_input() as pipe:
            app_ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            app_ui.build_application()
            task = asyncio.create_task(app_ui.run_async())
            await asyncio.sleep(0.05)

            # Initially focused on prompt
            self.assertIs(app_ui.application.layout.current_control, app_ui.prompt_control)

            # Open palette
            app_ui.open_overlay("palette", app_ui.palette_search_control)
            self.assertIs(app_ui.application.layout.current_control, app_ui.palette_search_control)

            # Open help over palette
            app_ui.open_overlay("help", app_ui.help_control)
            self.assertIs(app_ui.application.layout.current_control, app_ui.help_control)

            # Close top overlay (help) -> focus should return to palette_search_control
            app_ui.close_overlay()
            self.assertIs(app_ui.application.layout.current_control, app_ui.palette_search_control)

            # Close palette -> focus should return to prompt_control
            app_ui.close_overlay()
            self.assertIs(app_ui.application.layout.current_control, app_ui.prompt_control)

            app_ui.request_exit()
            await asyncio.wait_for(task, 2)

    async def test_ctrl_x_a_opens_live_agent_dashboard(self):
        """The global agent chord must not be shadowed by the model editor."""
        with create_pipe_input() as pipe:
            ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            ui.build_application()
            task = asyncio.create_task(ui.run_async())
            try:
                await asyncio.sleep(0.05)
                pipe.send_text("\x18a")
                await asyncio.sleep(0.08)
                self.assertEqual(ui.state.active_overlay, "agents")
                self.assertIs(ui.application.layout.current_control, ui.agents_control)
            finally:
                ui.request_exit()
                await asyncio.wait_for(task, 2)


    async def test_modal_letter_shortcuts_are_dispatched_with_active_overlay(self):
        from unittest.mock import AsyncMock
        with create_pipe_input() as pipe:
            ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            ui.build_application()
            task = asyncio.create_task(ui.run_async())
            try:
                await asyncio.sleep(0.05)
                ui.resolve_approval = AsyncMock()
                ui.state.pending_approvals.append({"approval_id": "keyboard", "tool_name": "run_command"})
                ui.open_overlay("permission", ui.permission_control)
                pipe.send_text("A")
                await asyncio.sleep(0.12)
                ui.resolve_approval.assert_awaited_once_with("once", expected_id="keyboard")
                ui.resolve_approval.reset_mock()
                pipe.send_text("G")
                await asyncio.sleep(0.12)
                ui.resolve_approval.assert_awaited_once_with("allow_all", expected_id="keyboard")
                ui.resolve_approval.reset_mock()
                pipe.send_text("w")
                await asyncio.sleep(0.12)
                ui.resolve_approval.assert_awaited_once_with("always_workspace", expected_id="keyboard")
                ui.close_overlay(cancel_pending=False)
                ui._set_autonomy_profile = AsyncMock()
                ui.open_overlay("autonomy_control", ui.autonomy_control)
                pipe.send_text("a")
                await asyncio.sleep(0.12)
                ui._set_autonomy_profile.assert_awaited_once_with("autonomous")
                ui._set_autonomy_profile.reset_mock()
                pipe.send_text("S")
                await asyncio.sleep(0.12)
                ui._set_autonomy_profile.assert_awaited_once_with("supervised")
            finally:
                ui.request_exit()
                await asyncio.wait_for(task, 2)

    async def test_project_prepare_keyboard_a_approves_exactly_once(self):
        with create_pipe_input() as pipe:
            ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            ui.build_application()
            received, release = asyncio.Event(), asyncio.Event()

            async def acknowledge(approval_id, allow):
                self.assertEqual(approval_id, "prepare")
                self.assertTrue(allow)
                received.set()
                await release.wait()
                return {"status": "ok", "decision": "approved", "execution_status": "running"}

            daemon = SimpleNamespace(approval_action=AsyncMock(side_effect=acknowledge),
                                     remember_approval=AsyncMock(), close=AsyncMock())
            ui.bridge._daemon_bridge = daemon
            task = asyncio.create_task(ui.run_async())
            try:
                await asyncio.sleep(0.05)
                ui._on_event(ApprovalRequired(
                    approval_request_id="prepare", conversation_id="conv", tool_name="project.prepare",
                    args={"toolchain": "maven", "project": "pom.xml", "cache": ".mvn-local/repo",
                          "network": True, "argv": ["mvn", "dependency:go-offline"],
                          "offline_argv": ["mvn", "-o", "test"]},
                ))
                self.assertIn("[A/Y]", ui._permission_text())
                pipe.send_text("G")
                await asyncio.sleep(0.1)
                self.assertIn("Atalho indisponível", ui._permission_text())
                daemon.approval_action.assert_not_awaited()
                pipe.send_text("A")
                await asyncio.wait_for(received.wait(), 2)
                self.assertEqual(ui.state.active_overlay, "permission")
                pipe.send_text("A")
                await asyncio.sleep(0.1)
                daemon.approval_action.assert_awaited_once_with("prepare", True)
                release.set()
                async with asyncio.timeout(2):
                    while ui.state.pending_approval is not None or ui.state.active_overlay == "permission":
                        await asyncio.sleep(0.01)
                daemon.remember_approval.assert_not_awaited()
                self.assertEqual(ui.state.status_text, "PROCESSING")
            finally:
                release.set()
                ui.request_exit()
                await asyncio.wait_for(task, 2)

    async def test_permission_stays_open_until_authority_confirms(self):
        opened = asyncio.Event()
        release = asyncio.Event()
        calls = []

        class PendingDaemon:
            daemon_mode = True
            is_active = False

            async def remember_approval(self, tool, scope, executable_identity=""):
                calls.append(("remember", tool, scope))
                return {"status": "ok"}

            async def resolve_approval(self, approval_id, allow):
                calls.append(("approve", approval_id, allow))
                opened.set()
                await release.wait()
                return {"status": "ok"}

        with create_pipe_input() as pipe:
            ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            ui.build_application()
            ui.bridge = PendingDaemon()
            ui.state.pending_approvals.append({
                "approval_id": "requested-once", "tool_name": "run_command",
                "turn_id": "turn", "conversation_id": "conv", "workspace_id": "ws",
                "action_hash": "test", "executable_identity": "model:testing"
            })
            ui.open_overlay("permission", ui.permission_control)
            task = asyncio.create_task(ui.resolve_approval("always_workspace"))
            await asyncio.wait_for(opened.wait(), 1)
            self.assertEqual(ui.state.active_overlay, "permission")
            self.assertIn("Enviando decisão", ui._permission_text())
            self.assertEqual(len(ui.state.pending_approvals), 1)
            await ui.resolve_approval("always_workspace")
            self.assertEqual([c[0] for c in calls], ["remember", "approve"])
            release.set()
            await asyncio.wait_for(task, 1)
            self.assertFalse(ui.state.pending_approvals)
            self.assertNotEqual(ui.state.active_overlay, "permission")

    async def test_terminal_keeps_alert_and_popup_until_explicit_decision(self):
        from io import StringIO

        from prompt_toolkit.data_structures import Size
        from prompt_toolkit.output.vt100 import Vt100_Output

        async def until(predicate):
            async with asyncio.timeout(2):
                while not predicate():
                    await asyncio.sleep(0.01)

        terminal = StringIO()
        output = Vt100_Output(terminal, lambda: Size(rows=40, columns=80), term="xterm", enable_cpr=False)
        default_title = "\x1b]2;K.I.T.T.\x07"
        pending_title = "\x1b]2;K.I.T.T. | Aprovação pendente\x07"
        with create_pipe_input() as pipe:
            ui = KittUIApp(self.runtime, "tui", input=pipe, output=output, no_animation=True)
            app = ui.build_application()
            daemon = SimpleNamespace(approval_action=AsyncMock(return_value={"status": "ok"}), close=AsyncMock())
            ui.bridge._daemon_bridge = daemon

            def top_line():
                screen = app.renderer.last_rendered_screen
                if screen is None:
                    return ""
                return "".join(screen.data_buffer[0][column].char for column in range(80)).strip()

            task = asyncio.create_task(app.run_async())
            try:
                await until(lambda: top_line() == "K.I.T.T." and default_title in terminal.getvalue())
                request = ApprovalRequired(
                    approval_request_id="request-first", conversation_id="conv",
                    tool_name="external_file_write", args={"path": "/outside/note.txt"},
                )
                ui._on_event(request)
                ui._on_event(request)
                await until(lambda: "Aprovação pendente (1)" in top_line())
                self.assertEqual(len(ui.state.pending_approvals), 1)
                self.assertEqual(terminal.getvalue().count(pending_title), 1)
                self.assertEqual(ui.state.active_overlay, "permission")
                self.assertIn("/outside/note.txt", ui._permission_text())
                self.assertNotIn("Allow-all", ui._permission_text())

                pipe.send_text("\r\x1b")
                await asyncio.sleep(0.65)  # terminal escape-prefix delay
                pipe.send_text("\x03")
                await asyncio.sleep(0.05)
                self.assertEqual(ui.state.active_overlay, "permission")
                self.assertIn("Aprovação pendente (1)", top_line())
                self.assertEqual(terminal.getvalue().count(pending_title), 1)
                daemon.approval_action.assert_not_awaited()

                pipe.send_text("y")
                await until(lambda: terminal.getvalue().count(default_title) == 2)
                self.assertEqual(top_line(), "K.I.T.T.")
                self.assertIsNone(ui.state.pending_approval)
                self.assertNotEqual(ui.state.active_overlay, "permission")
                daemon.approval_action.assert_awaited_once_with("request-first", True)
            finally:
                ui.request_exit()
                await asyncio.wait_for(task, 2)
                await ui.shutdown()
            self.assertIn("\x1b]2;\x07", terminal.getvalue())

    @unittest.skipUnless(
        os.name == "posix" and hasattr(os, "O_NOFOLLOW") and os.geteuid() != 0,
        "Exact host text writes intentionally require a non-root POSIX account",
    )
    async def test_direct_external_write_uses_exact_popup_and_reuses_approval(self):
        from pathlib import Path

        with tempfile.TemporaryDirectory() as outside, create_pipe_input() as pipe:
            path = Path(outside) / "outside.txt"
            path.write_text("before")
            ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            ui.build_application()
            try:
                ui._ensure_daemon_management = AsyncMock(return_value=False)
                await ui._execute_direct_tool("write_file", {"path": str(path), "content": "first"})
                self.assertEqual(path.read_text(), "before")
                self.assertEqual(ui.state.pending_approval["tool_name"], "external_file_write")
                self.assertIn(str(path), ui._permission_text())
                with patch.object(self.runtime.approval, "issue_grant", return_value=None):
                    await ui.resolve_approval("once")
                self.assertEqual(path.read_text(), "before")
                self.assertEqual(ui.state.active_overlay, "permission")
                self.assertIn("Decisão não confirmada", ui._permission_text())
                await ui.resolve_approval("once")
                self.assertEqual(path.read_text(), "first")
                self.assertIsNone(ui.state.pending_approval)
                self.assertNotEqual(ui.state.active_overlay, "permission")

                await ui._execute_direct_tool("write_file", {"path": str(path), "content": "second"})
                self.assertEqual(path.read_text(), "second")
                self.assertIsNone(ui.state.pending_approval)
            finally:
                await ui.shutdown()

    async def test_permission_mouse_click_dispatches_exactly_one_decision(self):
        from prompt_toolkit.mouse_events import MouseEventType

        class ConfirmingDaemon:
            daemon_mode = True
            is_active = False

            def __init__(self):
                self.calls = []

            async def remember_approval(self, tool_name, scope, executable_identity=""):
                self.calls.append(("remember", tool_name, scope))
                return {"status": "ok"}

            async def resolve_approval(self, approval_id, allow):
                self.calls.append(("approval", approval_id, allow))
                return {"status": "ok"}

        with create_pipe_input() as pipe:
            ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            ui.build_application()
            daemon = ConfirmingDaemon()
            ui.bridge = daemon
            ui.state.pending_approvals.append({
                "approval_id": "clicked", "tool_name": "run_command",
                "executable_identity": "USER:local",
            })
            ui.open_overlay("permission", ui.permission_control)
            ui._permission_text()
            regions = ui.interactions._regions["permission"]
            hit = next(region for region in regions if region.action == "permission.action"
                       and region.value[1] == "always_workspace")
            def event(kind):
                return SimpleNamespace(event_type=kind,
                                       position=SimpleNamespace(x=hit.x_start + 1, y=hit.y))
            ui._interactive_mouse_handler("permission", event(MouseEventType.MOUSE_DOWN))
            ui._interactive_mouse_handler("permission", event(MouseEventType.MOUSE_UP))
            await asyncio.sleep(0.02)
            self.assertEqual(daemon.calls, [
                ("remember", "run_command", "workspace"),
                ("approval", "clicked", True),
            ])
            self.assertFalse(ui.state.pending_approvals)
            self.assertNotEqual(ui.state.active_overlay, "permission")

    async def test_failed_daemon_approval_reopens_current_request(self):
        class FailedDaemon:
            daemon_mode = True
            is_active = False

            async def resolve_approval(self, approval_id, allow):
                raise RuntimeError("daemon refused approval")

        with create_pipe_input() as pipe:
            ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            ui.build_application()
            ui.bridge = FailedDaemon()
            ui.state.pending_approvals.append({
                "approval_id": "still-pending", "tool_name": "run_command"
            })
            ui.open_overlay("permission", ui.permission_control)
            await ui.resolve_approval("once")
            self.assertEqual(ui.state.active_overlay, "permission")
            self.assertEqual(ui.state.pending_approval["approval_id"], "still-pending")
            self.assertEqual(ui.state.status_text, "ERROR")

    async def test_daemon_negative_ack_does_not_discard_approval(self):
        class RejectedDaemon:
            daemon_mode = True
            is_active = False

            async def resolve_approval(self, approval_id, allow):
                return {"status": "rejected", "error": "stale request"}

        with create_pipe_input() as pipe:
            ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            ui.build_application()
            ui.bridge = RejectedDaemon()
            ui.state.pending_approvals.append({
                "approval_id": "still-pending", "tool_name": "run_command"
            })
            ui.open_overlay("permission", ui.permission_control)
            await ui.resolve_approval("once")
            self.assertEqual(ui.state.active_overlay, "permission")
            self.assertEqual(ui.state.pending_approval["approval_id"], "still-pending")
            self.assertEqual(ui.state.status_text, "ERROR")

    async def test_approved_action_execution_failure_does_not_reopen_modal(self):
        class FailedExecutionDaemon:
            daemon_mode = True
            is_active = False

            async def resolve_approval(self, approval_id, allow):
                return {
                    "status": "ok",
                    "decision": "approved",
                    "execution_status": "failed",
                    "execution_error": "Execution authority changed since approval",
                }

        with create_pipe_input() as pipe:
            ui = KittUIApp(
                self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True
            )
            ui.build_application()
            ui.bridge = FailedExecutionDaemon()
            ui.state.pending_approvals.append(
                {"approval_id": "decided", "tool_name": "run_command"}
            )
            ui.open_overlay("permission", ui.permission_control)
            await ui.resolve_approval("once")
            self.assertFalse(ui.state.pending_approvals)
            self.assertNotEqual(ui.state.active_overlay, "permission")
            self.assertEqual(ui.state.status_text, "ERROR")

    async def test_reverse_proxy_tab_switch_refreshes_data_and_focus(self):
        from unittest.mock import AsyncMock

        with create_pipe_input() as pipe:
            ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            ui.build_application()
            refresh = AsyncMock()
            ui._refresh_reverse_proxy = refresh
            ui.open_overlay("autonomy_control", ui.autonomy_control)
            selected = ui.overlay_manager.cycle_context_tab(1)
            await asyncio.sleep(0)
            self.assertEqual(selected, "reverse_proxy")
            refresh.assert_awaited_once()
            self.assertIs(ui.application.layout.current_control, ui.reverse_proxy_control)

    async def test_real_terminal_mouse_wheel_scrolls_transcript_not_editor(self):
        """SGR mouse wheel must reach the transcript Window through prompt_toolkit."""
        with create_pipe_input() as pipe:
            ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            ui.state.route = "session"
            for index in range(35):
                ui.state.append_message("assistant", f"History {index}: " + "long output " * 20)
            ui.build_application()
            runner = asyncio.create_task(ui.run_async())
            try:
                await asyncio.sleep(0.08)
                window = ui.transcript_window
                self.assertIsNotNone(window.render_info)
                before = window.render_info.vertical_scroll
                self.assertGreater(before, 0)
                ui.prompt_buffer.text = "keep editor text"
                pipe.send_text("\x1b[<64;5;5M")  # SGR wheel up inside transcript (x=5,y=5).
                await asyncio.sleep(0.08)
                after = window.render_info.vertical_scroll
                self.assertLess(after, before)
                self.assertGreaterEqual(after, before - 5)
                self.assertFalse(ui.state.follow_tail)
                self.assertEqual(ui.prompt_buffer.text, "keep editor text")
            finally:
                ui.request_exit()
                await asyncio.wait_for(runner, 2)

    async def test_modal_click_does_not_double_apply_scroll_offset(self):
        from prompt_toolkit.mouse_events import MouseEventType

        with create_pipe_input() as pipe:
            ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            ui.build_application()
            ui.state.pending_approvals.append({
                "approval_id": "mouse-target", "tool_name": "run_command",
            })
            ui.open_overlay("permission", ui.permission_control)
            ui._permission_text()
            hit = next(
                region for region in ui.interactions._regions["permission"]
                if region.action == "permission.action" and region.value[1] == "always_workspace"
            )
            ui.scrollable_windows["permission"].vertical_scroll = 6
            event = SimpleNamespace(
                event_type=MouseEventType.MOUSE_MOVE,
                position=SimpleNamespace(x=hit.x_start + 1, y=hit.y),
            )
            ui._interactive_mouse_handler("permission", event)
            self.assertEqual(ui.approval_menu_index, hit.value[0])

    async def test_workarea_mouse_and_scroll_are_independent_of_input_history(self):
        from kitt.interface.tui.interaction import InteractionMap
        from kitt.interface.tui.scroll import make_wheel_scroll_handler
        from prompt_toolkit.mouse_events import MouseEventType

        with create_pipe_input() as pipe:
            ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            ui.build_application()
            self.assertTrue(ui._mouse_capture_enabled())
            self.assertIsNone(ui.state.active_overlay)
        window = SimpleNamespace(
            vertical_scroll=10**9,
            render_info=SimpleNamespace(content_height=130, window_height=30, vertical_scroll=100)
        )
        wheel = make_wheel_scroll_handler(lambda: window, step=3)
        wheel(SimpleNamespace(event_type=MouseEventType.SCROLL_UP))
        self.assertEqual(window.vertical_scroll, 97)

        # A long wrapped line can occupy more visual rows than there are
        # logical lines. This must not clamp the current viewport to zero.
        window.render_info = SimpleNamespace(
            vertical_scroll=9, content_height=12, window_height=30
        )
        wheel(SimpleNamespace(event_type=MouseEventType.SCROLL_UP))
        self.assertEqual(window.vertical_scroll, 6)

        hits = InteractionMap()
        hits.add("permission", 0, 1, 8, "permission.action", "allow")
        self.assertIsNone(hits.release("permission", 3, 0))
        hits.press("permission", 3, 0)
        self.assertIsNotNone(hits.release("permission", 3, 0))

    async def test_mouse_wheel_on_virtualized_session_list_does_not_double_scroll(self):
        from prompt_toolkit.mouse_events import MouseEventType

        with create_pipe_input() as pipe:
            ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            ui.build_application()
            ui.session_picker_model.sessions = [
                {"id": str(i), "title": f"Session {i}"} for i in range(30)
            ]
            ui.session_picker_model.selected_index = 15
            window = ui.scrollable_windows["session_picker"]
            window.vertical_scroll = 4
            previous_text = ui._session_picker_text()

            event = SimpleNamespace(event_type=MouseEventType.SCROLL_DOWN)
            self.assertIsNone(window.content.mouse_handler(event))
            self.assertEqual(ui.session_picker_model.selected_index, 16)
            self.assertEqual(window.vertical_scroll, 4)
            self.assertNotEqual(previous_text, ui._session_picker_text())

    async def test_04_create_backend_mode_plain(self):
        """Verify create_backend mode=plain returns PlainLineUI."""
        backend = create_backend(self.runtime, mode="plain")
        self.assertIsInstance(backend, PlainLineUI)

    async def test_05_sidebar_toggle(self):
        """Verify sidebar open toggle state."""
        with create_pipe_input() as pipe:
            app_ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            self.assertFalse(app_ui.state.sidebar_open)
    async def test_cancelled_worker_does_not_block_or_overwrite_next_prompt(self):
        first_started = threading.Event()
        release_first = threading.Event()
        second_started = threading.Event()

        class BlockingProcessor:
            def run_turn(self, cmd):
                yield TurnStarted(
                    turn_id=cmd.turn_id,
                    conversation_id=cmd.conversation_id,
                    prompt=cmd.prompt,
                )
                if cmd.prompt == "First":
                    first_started.set()
                    release_first.wait(5)
                    yield TurnCompleted(response="stale")
                    return
                second_started.set()
                yield TurnCompleted(response="fresh")

            def cancel_turn(self, turn_id, reason, conversation_id=None):
                yield TurnCancelled(reason=reason)

        rt = SimpleNamespace(
            history=SimpleNamespace(
                repo=SimpleNamespace(save_message=lambda *a: None),
            ),
            processor=BlockingProcessor(),
        )
        events = []
        bridge = TurnEventBridge(rt, events.append, lambda: None)
        try:
            first_turn = await bridge.start("First", "conv-cancel", no_history=True)
            self.assertTrue(await asyncio.to_thread(first_started.wait, 2))

            await bridge.cancel("User pressed Ctrl+C")
            second_turn = await bridge.start("Second", "conv-cancel", no_history=True)

            self.assertNotEqual(first_turn, second_turn)
            self.assertTrue(
                await asyncio.to_thread(second_started.wait, 2),
                "replacement prompt must not wait for the cancelled worker",
            )
            await asyncio.wait_for(bridge._consumer, 2)

            completed = [
                event.response
                for event in events
                if isinstance(event, TurnCompleted)
            ]
            self.assertEqual(completed, ["fresh"])

            release_first.set()
            await asyncio.sleep(0.05)
            completed = [
                event.response
                for event in events
                if isinstance(event, TurnCompleted)
            ]
            self.assertEqual(completed, ["fresh"])
        finally:
            release_first.set()
            await bridge.shutdown()

    async def test_06_submit_enters_session_before_bridge_start_finishes(self):
        """A slow daemon/bootstrap must not leave the TUI looking frozen on home."""
        started = asyncio.Event()
        release = asyncio.Event()

        class SlowBridge:
            def __init__(self):
                self.is_active = False

            async def start(
                self,
                prompt,
                conversation_id,
                explicit_files=frozenset(),
                no_history=False,
                mode="auto",
            ):
                self.is_active = True
                started.set()
                await release.wait()
                self.is_active = False
                return "turn-ui-start"

        with create_pipe_input() as pipe:
            app_ui = KittUIApp(
                self.runtime,
                "tui",
                input=pipe,
                output=DummyOutput(),
                no_animation=True,
            )
            app_ui.bridge = SlowBridge()

            submit_task = asyncio.create_task(app_ui.submit("Implement feature"))
            await asyncio.wait_for(started.wait(), 1)

            self.assertEqual(app_ui.state.route, "session")
            self.assertTrue(app_ui.state.is_thinking)
            self.assertEqual(app_ui.state.status_text, "STARTING")
            self.assertEqual(
                [block.text for block in app_ui.state.transcript if block.kind == "user"],
                ["Implement feature"],
            )
            self.assertTrue(app_ui.state.active_tasks)

            app_ui._on_event(
                TurnStarted(
                    turn_id="turn-ui-start",
                    conversation_id=app_ui.state.active_conversation_id,
                    prompt="Implement feature",
                )
            )
            self.assertEqual(
                [block.text for block in app_ui.state.transcript if block.kind == "user"],
                ["Implement feature"],
            )
            self.assertEqual(app_ui.state.status_text, "SCANNING")

            release.set()
            await asyncio.wait_for(submit_task, 1)

    async def test_07_event_bridge_is_active_and_double_submit_guard(self):
        """Verify bridge.is_active status and submit error handling when turn is active."""
        class SlowProcessor:
            def run_turn(self, cmd):
                yield TurnStarted(turn_id=cmd.turn_id, conversation_id=cmd.conversation_id, prompt=cmd.prompt)
                yield TextDelta(delta="Working...")
                yield TurnCompleted(response="Done")

        rt = SimpleNamespace(
            history=SimpleNamespace(repo=SimpleNamespace(save_message=lambda *a: None), get_or_create_active=lambda: {"id": "c1"}),
            processor=SlowProcessor(),
            config=SimpleNamespace(history_enabled=False),
        )
        events = []
        bridge = TurnEventBridge(rt, events.append, lambda: None)
        self.assertFalse(bridge.is_active)
        await bridge.start("First", "c1", no_history=True)
        self.assertTrue(bridge.is_active)

        with create_pipe_input() as pipe:
            app_ui = KittUIApp(self.runtime, "tui", input=pipe, output=DummyOutput(), no_animation=True)
            app_ui.bridge = bridge
            # Second submit while bridge.is_active should return without raising exception
            await app_ui.submit("Second")
            await asyncio.wait_for(bridge._consumer, 2)
            await bridge.shutdown()
            self.assertFalse(bridge.is_active)

if __name__ == "__main__":
    unittest.main()
