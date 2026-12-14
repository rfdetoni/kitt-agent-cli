from __future__ import annotations

import io
import json
from unittest.mock import MagicMock, patch

import pytest

from kitt.domain.entities import ModelProfile
from kitt.adapters.providers.client import LLMClient
from kitt.domain.providers import LLMRequest
from kitt.adapters.providers.backends.openai_chat import OpenAIChatAdapter
from kitt.router.router import TaskRouter


def request_for(profile, session="conversation", metadata=None):
    registry = MagicMock()
    adapter = registry.get_adapter_for_protocol.return_value
    adapter.stream.side_effect = lambda request: iter(["done"])
    with patch("kitt.adapters.providers.client.resolve_endpoint_credential", return_value=None):
        with LLMClient(profile, registry=registry) as client:
            assert list(client.chat_stream([{"role": "user", "content": "inspect"}],
                session_key=session, request_metadata=metadata)) == ["done"]
    return adapter.stream.call_args.args[0]


def local_profile(**changes):
    values = dict(backend="local", model="fixture", protocol="openai-compatible",
                  base_url="http://127.0.0.1:8080", supports_prompt_cache=True)
    values.update(changes)
    return ModelProfile(**values)


def test_local_cache_key_is_stable_scoped_and_hides_identifiers():
    first = request_for(local_profile(), "private-conversation-" + "x" * 200)
    assert len(first.prompt_cache_key) == 64
    assert "private-conversation" not in first.prompt_cache_key
    assert request_for(local_profile(), "private-conversation-" + "x" * 200).prompt_cache_key == first.prompt_cache_key
    assert request_for(local_profile(), "other-conversation").prompt_cache_key != first.prompt_cache_key
    assert request_for(local_profile(model="other-model"), "private-conversation-" + "x" * 200).prompt_cache_key != first.prompt_cache_key
    assert request_for(local_profile(), None, {"conversation_id": "conversation"}).prompt_cache_key


@pytest.mark.parametrize("changes", [
    {"supports_prompt_cache": False},
    {"supports_prompt_cache": "true"},
    {"base_url": "https://remote.example/v1"},
    {"backend": "openai", "base_url": "http://127.0.0.1:3000"},
])
def test_unsupported_or_remote_profiles_omit_cache_key(changes):
    assert request_for(local_profile(**changes)).prompt_cache_key is None


def test_unscoped_request_omits_cache_key():
    assert request_for(local_profile(), session=None).prompt_cache_key is None


@pytest.mark.parametrize("cache_key", [None, "a" * 64])
def test_openai_payload_includes_key_only_when_requested(cache_key):
    response = io.BytesIO(b'data: {"choices":[{"delta":{"content":"done"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
    response.headers = {"Content-Type": "text/event-stream"}
    request = LLMRequest(model="fixture", messages=[], base_url="http://127.0.0.1:8080",
                         prompt_cache_key=cache_key)
    with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", return_value=response) as send:
        assert "".join(OpenAIChatAdapter().stream(request)) == "done"
    body = json.loads(send.call_args.args[0].data)
    if cache_key is None:
        assert "prompt_cache_key" not in body
    else:
        assert body["prompt_cache_key"] == cache_key


def test_explicit_capability_survives_router_save_load(tmp_path):
    router = TaskRouter(str(tmp_path))
    router.config.profiles["execute"] = local_profile()
    router.save_config(str(tmp_path))
    restored = TaskRouter(str(tmp_path)).config.profiles["execute"]
    assert restored.supports_prompt_cache is True
