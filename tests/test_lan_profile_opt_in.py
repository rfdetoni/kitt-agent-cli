from __future__ import annotations

import io
import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from kitt.adapters.providers.backends.local_server import clear_probe_cache
from kitt.adapters.providers.client import LLMClient
from kitt.adapters.providers.endpoint_security import ProviderEndpointTrustStore
from kitt.adapters.providers.failover import FailoverLLMClient, ProviderCircuitPool
from kitt.adapters.providers.http_security import RedirectBlockedError, secure_urlopen
from kitt.domain.entities import ModelProfile
from kitt.domain.local_model import default_think, effective_max_output_tokens, is_local_profile, tier_for_profile
from kitt.domain.providers import ProviderAuthError, ProviderConnectionError
from kitt.router.router import TaskRouter


LAN = "http://192.168.1.8:8080/v1"
SHELL_TOOL = [{"name": "kitt_runtime", "args": {"operation": "string"}}]
PROMPT = [{"role": "user", "content": "synthetic"}]


def _profile(**changes):
    return replace(ModelProfile(
        backend="rustingstrata", protocol="rustingstrata", model="qwen4-test",
        base_url=LAN, context_window=65_536, trust_local_network=True,
    ), **changes)


@pytest.fixture(autouse=True)
def isolate_probe_cache():
    clear_probe_cache()
    yield
    clear_probe_cache()


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data",
    "http://169.254.170.2",
    "https://203.0.113.1",
    "http://private.lan",
    "http://name@192.168.1.8",
    "http://192.168.1.8?hostname=another",
    "http://192.168.1.8:99999",
])
def test_ineligible_opt_in_fails_before_credentials(monkeypatch, url):
    resolve = Mock()
    monkeypatch.setattr("kitt.adapters.providers.client.resolve_endpoint_credential", resolve)
    profile = _profile(base_url=url)
    assert not is_local_profile(profile)
    with pytest.raises(ProviderAuthError, match="trust_local_network requires"):
        list(LLMClient(profile).chat_stream(PROMPT))
    resolve.assert_not_called()


def test_opt_in_does_not_replace_existing_endpoint_authorization(tmp_path, monkeypatch):
    policy = ProviderEndpointTrustStore(tmp_path / "state" / "trust.json")
    send = Mock()
    monkeypatch.setattr("kitt.adapters.providers.backends.local_server.secure_urlopen", send)
    with pytest.raises(ProviderAuthError):
        list(LLMClient(_profile(), endpoint_policy=policy).chat_stream(PROMPT))
    send.assert_not_called()


def test_workspace_roundtrip_keeps_explicit_tier_and_think_off(tmp_path):
    config = tmp_path / ".kitt-router.json"
    config.write_text(json.dumps({"profiles": {
        "execute": {"backend": "rustingstrata", "model": "qwen4-test", "base_url": LAN,
                    "trust_local_network": True, "tier": "tiny", "action_rounds_think_off": True,
                    "context_window": 65_536},
        "not-trusted": {"backend": "rustingstrata", "model": "qwen4-test", "base_url": LAN,
                        "trust_local_network": "true", "tier": [], "action_rounds_think_off": "true"},
    }}))
    router = TaskRouter(str(tmp_path))
    router.save_config(str(tmp_path))
    profiles = TaskRouter(str(tmp_path)).config.profiles
    assert profiles["execute"].trust_local_network is True
    assert profiles["execute"].action_rounds_think_off is True
    assert profiles["execute"].context_window == 65_536
    assert tier_for_profile(profiles["execute"]).name == "tiny"
    assert effective_max_output_tokens(profiles["execute"]) == 768
    assert default_think(profiles["execute"], action_round=True) is False
    assert default_think(profiles["execute"], action_round=False) is None
    assert profiles["not-trusted"].trust_local_network is False
    assert profiles["not-trusted"].action_rounds_think_off is None
    assert profiles["not-trusted"].tier is None


def test_strata_lan_discovery_schema_fallback_and_cache_metrics(tmp_path, monkeypatch):
    import urllib.error

    policy = ProviderEndpointTrustStore(tmp_path / "state" / "trust.json")
    policy.trust("rustingstrata", LAN)
    requests = []
    props = Mock(side_effect=lambda req, **_opts: io.BytesIO(json.dumps({
        "default_generation_settings": {"n_ctx": 65_536},
        "model_alias": "qwen4-test", "total_slots": 1,
    }).encode()))
    monkeypatch.setattr("kitt.adapters.providers.backends.local_server.secure_urlopen", props)

    def fake_send(req, **_opts):
        requests.append(json.loads(req.data))
        if len(requests) == 1:
            raise urllib.error.HTTPError(req.full_url, 400, "unsupported schema", {},
                                         io.BytesIO(b'{"error":{"message":"unsupported schema"}}'))
        event = {"choices": [{"delta": {"content": '{"type":"final","content":"ok"}'},
                              "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 16, "completion_tokens": 4},
                 "timings": {"cache_n": 6, "prompt_n": 10, "prompt_ms": 8.5}}
        return io.BytesIO(b"data: " + json.dumps(event).encode() + b"\n\ndata: [DONE]\n\n")

    monkeypatch.setattr("kitt.adapters.providers.backends.openai_chat.secure_urlopen", fake_send)
    client = LLMClient(_profile(action_rounds_think_off=True), endpoint_policy=policy)
    usage = []
    for _ in range(2):
        chunks = list(client.chat_stream(PROMPT, tool_definitions=SHELL_TOOL,
                                         session_key="s", usage_callback=usage.append))
        assert list(chunks) == ['{"type":"final","content":"ok"}']
    assert props.call_count == 1
    assert requests[0]["response_format"]["type"] == "json_schema"
    assert requests[1]["grammar"] and "response_format" not in requests[1]
    assert all(p["reasoning_effort"] == "none" for p in requests)
    assert all(p["chat_template_kwargs"] == {
        "enable_thinking": False, "preserve_thinking": True,
    } for p in requests)
    assert all("id_slot" not in p and "cache_prompt" not in p for p in requests)
    assert usage[0]["prompt_tokens_details"]["cached_tokens"] == 6
    assert usage[0]["timings"]["prompt_ms"] == 8.5


def test_missing_props_is_cached_and_falls_back_to_text(tmp_path, monkeypatch):
    policy = ProviderEndpointTrustStore(tmp_path / "state" / "trust.json")
    policy.trust("rustingstrata", LAN)
    probe = Mock(side_effect=OSError("no props"))
    monkeypatch.setattr("kitt.adapters.providers.backends.local_server.secure_urlopen", probe)
    payloads = []

    def fake_send(req, **_opts):
        payloads.append(json.loads(req.data))
        return io.BytesIO(b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')

    monkeypatch.setattr("kitt.adapters.providers.backends.openai_chat.secure_urlopen", fake_send)
    client = LLMClient(_profile(supports_json=True, supports_grammar=True, supports_tools=True),
                       endpoint_policy=policy)
    for _ in range(2):
        assert list(client.chat_stream(PROMPT, tool_definitions=SHELL_TOOL)) == ["ok"]
    assert probe.call_count == 1
    assert all(not ({"response_format", "grammar", "tools"} & p.keys()) for p in payloads)


def test_lan_uses_bounded_local_retries_and_no_cloud_failover():
    profile = _profile()
    selected = LLMClient(profile).retry_policy.config
    assert (selected.max_retries, selected.base_delay_ms, selected.max_delay_ms, selected.retry_timeouts) == (
        2, 250, 1000, False)
    assert not is_local_profile(replace(profile, trust_local_network=False))
    cloud = ModelProfile(backend="openai", model="other", base_url="https://api.openai.com")
    down = Mock()
    down.chat_stream.side_effect = ProviderConnectionError("connection refused")
    client_factory = Mock(return_value=down)
    failover = FailoverLLMClient(ProviderCircuitPool(), profile, [cloud], client_factory=client_factory)
    with pytest.raises(ProviderConnectionError, match="refused"):
        list(failover.chat_stream(PROMPT))
    client_factory.assert_called_once_with(profile)


def test_lan_uses_direct_no_redirect_opener(monkeypatch):
    import urllib.request
    from kitt.adapters.providers import http_security

    direct = Mock()
    proxy = Mock()
    redirect = RedirectBlockedError(LAN, 302, "redirect blocked", {}, None)
    direct.open.side_effect = redirect
    monkeypatch.setattr(http_security, "_LOCAL_OPENER", direct)
    monkeypatch.setattr(http_security, "_OPENER", proxy)
    with pytest.raises(RedirectBlockedError):
        secure_urlopen(urllib.request.Request(LAN), timeout=0.1)
    direct.open.assert_called_once()
    proxy.open.assert_not_called()


def test_session_command_reports_measured_cache_without_guessing(tmp_path, capsys):
    from kitt.evidence.ledger import SessionLedger
    from kitt.history.database import HistoryDatabase
    from kitt.history.repository import HistoryRepository, resolve_workspace_identity
    from kitt.interface.cli.main import main

    root = str(tmp_path)
    db = HistoryDatabase(root)
    try:
        workspace = resolve_workspace_identity(db, root)
        conversation = HistoryRepository(db).create_conversation(workspace.id)
        SessionLedger(db).append_event(conversation["id"], "ContextCacheObserved", {
            "prompt_tokens": 5, "cached_tokens": 8, "new_prefill_tokens": None,
            "prompt_n": 6, "cache_n": 8, "prompt_ms": 3.4, "ttft_ms": 4.5,
            "first_divergent_message_index": 2, "secret": "do not expose",
        })
    finally:
        db.close()

    assert main(["--root", root, "sessions", "--json"]) == 0
    row = json.loads(capsys.readouterr().out)["sessions"][0]
    assert row["latest_provider_cache"] == {
        "prompt_tokens": 5, "cached_tokens": 8, "new_prefill_tokens": None,
        "prompt_n": 6, "cache_n": 8, "prompt_ms": 3.4, "ttft_ms": 4.5,
        "first_divergent_message_index": 2,
    }


def test_prefix_observation_compares_append_only_messages_without_retaining_text():
    from types import SimpleNamespace

    from kitt.core.turn_model import _record_provider_prefix

    host = SimpleNamespace()
    scope = ("conversation", "model")
    assert _record_provider_prefix(host, scope, PROMPT) is None
    stable = [*PROMPT, {"role": "assistant", "content": "reply"}]
    assert _record_provider_prefix(host, scope, stable) is None
    modified = [{"role": "user", "content": "different"}, stable[1]]
    assert _record_provider_prefix(host, scope, modified) == 0
    assert all(type(item) is bytes and len(item) == 32
               for item in host._provider_prefix_observations[scope])
