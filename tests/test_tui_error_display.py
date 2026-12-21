from types import SimpleNamespace

import pytest

from kitt.core.turn_events import TurnFailed
from kitt.interface.tui.fallback import _format_plain_error
from kitt.interface.tui.interaction import InteractionMap
from kitt.interface.tui.reducer import reduce_ui_event
from kitt.interface.tui.render.core import _toast_text, _transcript_text
from kitt.interface.tui.state import UIState


@pytest.mark.parametrize("recoverable", [False, True])
def test_full_multiline_failure_is_available_in_tui_and_plain_mode(recoverable):
    first_line = "Provider failure: " + "diagnostic context " * 24 + "first-line suffix"
    error = first_line + "\r\nSecond line: \x1b[31mexact cause at the end\x1b[0m"
    state = reduce_ui_event(UIState(), TurnFailed(error=error, recoverable=recoverable))
    ui = SimpleNamespace(
        state=state,
        interactions=InteractionMap(),
        prompt_buffer=SimpleNamespace(text=""),
    )

    transcript = "".join(text for _, text in _transcript_text(ui))
    assert first_line + "\n" in transcript
    assert "Second line: exact cause at the end" in transcript
    assert "\x1b" not in transcript

    plain = _format_plain_error(error)
    assert first_line + "\nSecond line: exact cause at the end" in plain
    assert "\x1b" not in plain

    notice = _toast_text(ui)
    assert "histórico" in notice
    assert notice.count("\n") == 1
    if recoverable:
        assert "[c] Continuar" in notice
        assert "[r] Tentar novamente" in notice


def test_decoded_provider_message_is_not_truncated_and_remains_terminal_safe():
    import json

    message = "diagnostic context " * 24 + "\nexact server cause\x1b[31m"
    error = 'HTTP 502 - ' + json.dumps({"error": {"message": message}})
    plain = _format_plain_error(error)
    assert "HTTP 502: " + message.removesuffix("\x1b[31m") in plain
    assert "\x1b" not in plain
