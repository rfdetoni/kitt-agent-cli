"""OpenAI-compatible SSE failures must not release buffered host actions."""
import io
import json
import urllib.error
from unittest.mock import patch

import pytest

from kitt.adapters.providers.backends.openai_chat import OpenAIChatAdapter
from kitt.domain.providers import LLMRequest, ProviderModelNotFoundError, ProviderProtocolError, ShellResponse


def _request():
    return LLMRequest(model="fixture", base_url="http://localhost:1234/v1", messages=[],
                      structured_action=True, wire_format="shell")


def _delta():
    envelope = json.dumps({"type": "shell", "content": "echo benign"})
    return b"data: " + json.dumps({"choices": [{"delta": {"content": envelope}}]}).encode() + b"\n\n"


_FINISH = b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
_DONE = b"data: [DONE]\n\n"


@pytest.mark.parametrize("damaged_frame", [b"data: {malformed\n\n", b'data: {"text":"\xff"}\n\n'])
def test_damaged_frame_rejected_even_with_terminal_marker(damaged_frame):
    raw = _delta() + damaged_frame + _FINISH + _DONE
    received = []
    with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", return_value=io.BytesIO(raw)):
        with pytest.raises(ProviderProtocolError, match="response discarded"):
            for response in OpenAIChatAdapter().stream(_request()):
                received.append(response)
    assert not received


@pytest.mark.parametrize("terminal", [_FINISH, _DONE, _FINISH + _DONE])
def test_comments_empty_data_metadata_and_valid_terminal_remain_supported(terminal):
    raw = b': keep-alive\n\ndata: \n\nevent: ping\ndata: {"type":"ping"}\n\n' + _delta() + terminal
    with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", return_value=io.BytesIO(raw)):
        received = list(OpenAIChatAdapter().stream(_request()))
    assert len(received) == 1 and isinstance(received[0], ShellResponse)
    assert json.loads(received[0])["content"] == "echo benign"


def test_eof_before_terminal_has_frame_count_and_never_releases_action():
    received = []
    with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", return_value=io.BytesIO(_delta())):
        with pytest.raises(ProviderProtocolError, match="before a completion marker after 1 data frames"):
            for response in OpenAIChatAdapter().stream(_request()):
                received.append(response)
    assert not received


@pytest.mark.parametrize("body, guided", [
    ({"error":{"code":"model_not_found","message":"requested model is not active"}}, True),
    ({"error":{"message":"route not found"}}, False),
])
def test_404_guidance_does_not_query_or_switch_models(body, guided):
    error = urllib.error.HTTPError("http://localhost:1234/v1/chat/completions", 404, "Not Found", {},
                                   io.BytesIO(json.dumps(body).encode()))
    with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", side_effect=error) as request:
        with pytest.raises(ProviderModelNotFoundError) as caught:
            list(OpenAIChatAdapter().stream(_request()))
    assert ("select the exact model id" in str(caught.value)) is guided
    request.assert_called_once()
