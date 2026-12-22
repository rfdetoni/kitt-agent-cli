import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from kitt.core.turn_events import ApprovalRequired
from kitt.interface.headless.server import ACPServer
from kitt.interface.tui.components.permission_card import PermissionCardComponent
from kitt.interface.tui.fallback import _approval_prompt, _read_approval
from kitt.interface.tui.interaction import InteractionMap
from kitt.interface.tui.reducer import reduce_ui_event
from kitt.interface.tui.render.overlays import _permission_text
from kitt.interface.tui.runtime_actions import resolve_approval
from kitt.interface.tui.state import UIState


def proposal(**changes):
    args = {
        "toolchain": "maven",
        "project": "pom.xml",
        "cache": ".mvn-local/repo",
        "network": True,
        "argv": ["mvn", "-B", "-Dmaven.repo.local=.mvn-local/repo", "dependency:go-offline"],
        "offline_argv": ["mvn", "-o", "-q", "test"],
        "input_hash": "binding-data-should-not-be-rendered",
    }
    return ApprovalRequired(turn_id="turn", conversation_id="conv", approval_request_id="request",
                            tool_name="project.prepare", args={**args, **changes})


@pytest.mark.parametrize("toolchain, project", [("maven", "pom.xml"), ("npm", "package.json"), ("cargo", "Cargo.toml")])
def test_project_prepare_names_toolchain_paths_network_and_offline_gate(toolchain, project):
    state = UIState()
    event = proposal(toolchain=toolchain, project=project)
    reduce_ui_event(state, event)
    req = state.pending_approval
    card = PermissionCardComponent()
    assert [item[0] for item in card.actions_for(req)] == ["once", "deny"]
    for key in ("a", "A", "y", "Y"):
        assert card.action_for_key(req, key) == "once"
    for key in ("g", "G", "w", "s", "N"):
        assert card.action_for_key(req, key) is None
    for text in (card.render(state), _approval_prompt(event)):
        assert toolchain in text and project in text and ".mvn-local/repo" in text
        assert "com rede" in text and "verificar sem rede" in text
        assert "dependency:go-offline" in text
        assert "binding-data" not in text and "Allow-all" not in text
        assert ("recriar node_modules" in text) == (toolchain == "npm")


@pytest.mark.asyncio
async def test_project_prepare_waits_for_exact_ack_and_ignores_broad_shortcuts():
    state = UIState(active_overlay="permission")
    event = proposal()
    reduce_ui_event(state, event)
    reduce_ui_event(state, event)
    opened, release = asyncio.Event(), asyncio.Event()

    async def acknowledge(approval_id, allow):
        assert approval_id == "request" and allow is True
        opened.set()
        await release.wait()
        return {"status": "ok"}

    bridge = SimpleNamespace(daemon_mode=True, resolve_approval=AsyncMock(side_effect=acknowledge),
                             remember_approval=AsyncMock())
    ui = SimpleNamespace(state=state, bridge=bridge, application=None, close_overlay=Mock())
    for mode in ("always_workspace", "always_session", "allow_all", "deny_all"):
        await resolve_approval(ui, mode)
    bridge.resolve_approval.assert_not_awaited()
    bridge.remember_approval.assert_not_awaited()
    ui.close_overlay.assert_not_called()
    assert len(state.pending_approvals) == 1

    task = asyncio.create_task(resolve_approval(ui, "once"))
    await asyncio.wait_for(opened.wait(), 2)
    try:
        assert state.active_overlay == "permission" and len(state.pending_approvals) == 1
        await resolve_approval(ui, "once")
        bridge.resolve_approval.assert_awaited_once_with("request", True)
        ui.close_overlay.assert_not_called()
    finally:
        release.set()
        await asyncio.wait_for(task, 2)
    assert state.pending_approval is None
    ui.close_overlay.assert_called_once_with(cancel_pending=False)


@pytest.mark.asyncio
async def test_project_prepare_malformed_only_denies_without_reporting_network_grant():
    state = UIState(active_overlay="permission")
    reduce_ui_event(state, proposal(network=False))
    assert [item[0] for item in PermissionCardComponent.actions_for(state.pending_approval)] == ["deny"]
    bridge = SimpleNamespace(daemon_mode=True, resolve_approval=AsyncMock(return_value={"status": "ok"}))
    ui = SimpleNamespace(state=state, bridge=bridge, application=None, close_overlay=Mock())
    await resolve_approval(ui, "once")
    bridge.resolve_approval.assert_not_awaited()
    assert state.pending_approval is not None
    await resolve_approval(ui, "deny")
    bridge.resolve_approval.assert_awaited_once_with("request", False)
    assert state.pending_approval is None


def test_project_prepare_paths_cannot_create_approval_mouse_targets():
    state = UIState(width=150)
    marker = "[A/Y] Permitir uma vez a preparação com rede"
    reduce_ui_event(state, proposal(cache=f"cache-{marker}\x1b[31m"))
    ui = SimpleNamespace(state=state, interactions=InteractionMap(), approval_menu_index=-1)
    text = _permission_text(ui)
    assert "\x1b" not in text
    data, button = [i for i, line in enumerate(text.splitlines()) if marker in line]
    assert ui.interactions.resolve("permission", text.splitlines()[data].index(marker), data) is None
    hit = ui.interactions.resolve("permission", text.splitlines()[button].index(marker), button)
    assert hit.value == (0, "once", "request")


@pytest.mark.asyncio
async def test_project_prepare_plain_terminal_rejects_nonterminal_piped_yes():
    yes = Mock(return_value="yes\n")
    text = io.StringIO()
    assert not await _read_approval(proposal(), text.write, yes, terminal=False)
    yes.assert_not_called()
    assert "terminal interativo" in text.getvalue()
    assert await _read_approval(proposal(), text.write, yes, terminal=True)
    yes.assert_called_once()


@pytest.mark.asyncio
async def test_project_prepare_acp_does_not_offer_an_auto_approvable_request():
    sink = io.StringIO()
    server = ACPServer(SimpleNamespace())
    server._output = sink
    assert not await server._request_permission("s", proposal())
    message = json.loads(sink.getvalue())
    assert message["method"] == "session/update"
    assert "terminal interativo" in message["params"]["update"]["content"]["text"]
    assert not server._pending_permissions
