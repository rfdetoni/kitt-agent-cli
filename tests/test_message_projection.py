from kitt.composition.turn import build_turn_processor
import io
import json
import urllib.error

import pytest

from kitt.domain.context_projection import project_messages
from kitt.domain.providers import ProviderContextOverflowError, ProviderProtocolError
from kitt.adapters.providers.backends.base import handle_http_error


def test_projection_preserves_intent_live_tail_and_whole_json_units():
    frame = '<kitt-tool>' + json.dumps({"content": "<think>literal file content</think>" + "x" * 500}) + '</kitt-tool>'
    messages = [{"role": "user", "content": "original intent"}, {"role": "assistant", "content": "accepted"},
        {"role": "assistant", "content": frame}, {"role": "user", "content": "tool result from the host."},
        {"role": "user", "content": "latest typed user"},
        {"role": "assistant", "content": "live proposal"}, {"role": "user", "content": "live tool result from the host."}]
    result = project_messages(messages, fixed_tokens=10, max_input_tokens=200, count=len)
    assert result.removed_messages == 2
    assert list(result.messages) == messages[:2] + messages[4:]
    assert result.after_tokens <= 200
    assert messages[2]["content"] == frame
    unchanged = project_messages(messages, fixed_tokens=10, max_input_tokens=10000, count=len)
    assert unchanged.messages[2]["content"] == frame


def test_projection_drops_only_consumed_thinking_prefix_and_fails_closed():
    messages = [{"role": "user", "content": "intent"}, {"role": "assistant", "content": "accepted"},
        {"role": "assistant", "content": "<think>private reasoning</think>evidence"},
        {"role": "user", "content": "more intent"}, {"role": "assistant", "content": "latest"}]
    result = project_messages(messages, fixed_tokens=0, max_input_tokens=1000, count=len)
    assert result.messages[2]["content"] == "evidence"
    assert messages[2]["content"].startswith("<think>")
    with pytest.raises(ValueError, match="Protected user intent"):
        project_messages(messages, fixed_tokens=1000, max_input_tokens=5, count=len)


def test_context_overflow_http_classification_is_narrow():
    error = urllib.error.HTTPError("http://localhost", 400, "bad input", {}, io.BytesIO(b'context_length_exceeded'))
    with pytest.raises(ProviderContextOverflowError):
        handle_http_error(error, "http://localhost")
    other = urllib.error.HTTPError("http://localhost", 400, "bad input", {}, io.BytesIO(b'invalid schema'))
    with pytest.raises(ProviderProtocolError) as caught:
        handle_http_error(other, "http://localhost")
    assert not isinstance(caught.value, ProviderContextOverflowError)


def test_local_context_overflow_retries_at_most_once(tmp_path):
    from unittest.mock import patch
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_events import TurnFailed
    from kitt.domain.entities import ModelProfile

    class Client:
        profile = ModelProfile(backend="ollama", model="local", context_window=32768)

    processor = build_turn_processor(str(tmp_path), execution_client=Client(),
        config=RuntimeConfig(history_enabled=False, persistence_enabled=False))
    try:
        with patch.object(processor, "_stream_execution_response",
            side_effect=ProviderContextOverflowError("context_length_exceeded")) as stream, patch.object(
                processor, "_rebudget_execution_messages") as project:
            events = list(processor.run_turn(TurnCommand("conv", "Say hello.", no_history=True)))
        assert stream.call_count == 2
        assert sum("max_input_tokens" in call.kwargs for call in project.call_args_list) == 1
        assert any(isinstance(event, TurnFailed) for event in events)
    finally:
        processor.close()
        processor.registry.close()
