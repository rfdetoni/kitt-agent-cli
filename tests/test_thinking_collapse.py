"""Thinking block: compact by default, Ctrl+O expands (display only)."""
from __future__ import annotations

from types import SimpleNamespace

from kitt.core.agent_runtime import _durable_event_payload
from kitt.core.turn_events import ThinkingCompleted, ThinkingDelta, ThinkingStarted
from kitt.interface.tui.reducer import reduce_ui_event
from kitt.interface.tui.render.core import _transcript_text
from kitt.interface.tui.state import TranscriptBlock, UIState
from kitt.security.public_events import sanitize_public_event_payload


def _render(state: UIState) -> str:
    ui = SimpleNamespace(state=state)
    return "".join(text for _, text in _transcript_text(ui))


def _thought_state() -> UIState:
    state = UIState()
    state.active_turn_id = "turn-1"
    state.is_thinking = True
    reduce_ui_event(state, ThinkingStarted())
    reduce_ui_event(state, ThinkingDelta(delta="primeira linha\nsegunda "))
    reduce_ui_event(state, ThinkingDelta(delta="linha\nterceira"))
    return state


def test_thought_block_starts_collapsed_and_accumulates() -> None:
    state = _thought_state()
    block = state.transcript[-1]
    assert block.kind == "thought"
    assert block.collapsed is True
    assert block.metadata["thinking_text"] == "primeira linha\nsegunda linha\nterceira"


def test_collapsed_render_is_one_summary_line_with_hint() -> None:
    state = _thought_state()
    reduce_ui_event(state, ThinkingCompleted(duration_ms=3000, tokens=42))
    output = _render(state)
    assert "Pensou por 3s, 42 tokens, 3 linhas" in output
    assert "ctrl+o para expandir" in output
    assert "primeira linha" not in output


def test_ctrl_o_expands_and_collapses_latest_thought() -> None:
    state = _thought_state()
    reduce_ui_event(state, ThinkingCompleted(duration_ms=3000, tokens=42))
    # A later tool block must not steal the Ctrl+O target from the thought.
    state.transcript.append(
        TranscriptBlock("tool-1", "tool", "● RepoRead(path=x)", "done", collapsed=True)
    )
    state.toggle_last_tool_collapse()
    output = _render(state)
    assert "    primeira linha" in output
    assert "    terceira" in output
    assert "ctrl+o para recolher" in output
    state.toggle_last_tool_collapse()
    assert "primeira linha" not in _render(state)


def test_expanded_streaming_shows_partial_and_updates() -> None:
    state = _thought_state()
    state.toggle_last_tool_collapse()
    output = _render(state)
    assert "Pensando" in output
    assert "    primeira linha" in output
    reduce_ui_event(state, ThinkingDelta(delta="\nquarta"))
    assert "    quarta" in _render(state)


def test_multiple_thought_blocks_toggle_only_latest() -> None:
    state = _thought_state()
    reduce_ui_event(state, ThinkingCompleted(duration_ms=1000, tokens=10))
    reduce_ui_event(state, ThinkingStarted())
    reduce_ui_event(state, ThinkingDelta(delta="outro pensamento"))
    reduce_ui_event(state, ThinkingCompleted(duration_ms=2000, tokens=5))
    state.toggle_last_tool_collapse()
    output = _render(state)
    assert "outro pensamento" in output
    assert "primeira linha" not in output


def test_empty_thinking_keeps_summary_only() -> None:
    state = UIState()
    state.active_turn_id = "turn-1"
    reduce_ui_event(state, ThinkingStarted())
    reduce_ui_event(state, ThinkingCompleted(duration_ms=1000, tokens=0))
    output = _render(state)
    assert "Pensou por 1s" in output
    assert "linhas" not in output


def test_thinking_delta_never_persisted_or_public() -> None:
    event = ThinkingDelta(delta="segredo do raciocínio")
    assert _durable_event_payload(event) == {}
    sanitized = sanitize_public_event_payload("ThinkingDelta", {"delta": "segredo"})
    assert "segredo" not in str(sanitized)
    # TextDelta payloads are not reasoning events and keep their delta.
    assert sanitize_public_event_payload("TextDelta", {"delta": "olá"})["delta"] == "olá"


def test_thinking_text_is_bounded() -> None:
    state = UIState()
    reduce_ui_event(state, ThinkingStarted())
    reduce_ui_event(state, ThinkingDelta(delta="x" * 70_000))
    block = state.transcript[-1]
    assert len(block.metadata["thinking_text"]) == 65_536
    assert block.metadata["thinking_truncated"] is True


def test_model_stream_emits_thinking_deltas_incrementally() -> None:
    from pathlib import Path

    from kitt.core.turn_events import TextDelta
    from kitt.core.turn_model import TurnModelMixin

    class Host(TurnModelMixin):
        root_path = Path(".")
        execution_budgets: dict = {}

        def _cancel_requested(self, turn_id):  # noqa: ANN001, ANN202
            return False

        def _record_latency(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            pass

    class Client:
        profile = SimpleNamespace(
            backend="ollama", model="qwen3:8b", context_window=8192
        )

        def chat_stream(self, messages, **kwargs):  # noqa: ANN001, ANN003, ANN202
            yield "<think>linha um\nlin"
            yield "ha dois</thi"
            yield "nk>Resposta final"

    events = list(
        Host()._stream_execution_response(
            Client(),
            [{"role": "user", "content": "oi"}],
            "sys",
            conversation_id="c1",
            turn_id="t1",
            route="execution",
        )
    )
    deltas = [ev.delta for _, ev in events if isinstance(ev, ThinkingDelta)]
    assert "".join(deltas) == "linha um\nlinha dois"
    assert any(isinstance(ev, ThinkingCompleted) for _, ev in events)
    visible = "".join(ev.delta for _, ev in events if isinstance(ev, TextDelta))
    assert visible == "Resposta final"
