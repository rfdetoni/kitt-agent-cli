from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from kitt.core.turn_events import ApprovalRequired
from kitt.interface.tui.components.permission_card import PermissionCardComponent
from kitt.interface.tui.fallback import _approval_prompt
from kitt.interface.tui.runtime_actions import _resolve_approval_once


def test_external_write_shows_exact_file_and_no_broad_choices():
    path = "/home/person/Documents/project-note.txt"
    args = {"path": path, "content": "do not display this content"}
    req = {"tool_name": "external_file_write", "args": args}
    state = SimpleNamespace(pending_approvals=[req])
    card = PermissionCardComponent()
    assert [option[0] for option in card.actions_for(req)] == ["once", "deny"]
    render = card.render(state)
    assert path in render
    assert "permanente" in render
    assert "Allow-all" not in render
    assert args["content"] not in render
    prompt = _approval_prompt(ApprovalRequired(tool_name=req["tool_name"], args=args))
    assert path in prompt and "future writes to this exact file" in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["allow_all", "always_workspace", "always_session"])
async def test_external_write_rejects_broad_shortcuts_before_calling_approval(mode):
    state = SimpleNamespace(
        pending_approval={"tool_name": "external_file_write"},
        add_toast=Mock(),
    )
    await _resolve_approval_once(SimpleNamespace(state=state), mode)
    state.add_toast.assert_called_once()
