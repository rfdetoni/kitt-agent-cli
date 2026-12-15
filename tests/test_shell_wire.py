from __future__ import annotations

import hashlib
import json
import urllib.error
from dataclasses import replace

import pytest

from kitt.adapters.providers.backends.openai_chat import OpenAIChatAdapter
from kitt.adapters.providers.backends.ollama import OllamaAdapter
from kitt.adapters.providers.constrained import bridge_from_action_envelope, select_action_route
from kitt.composition.turn import build_turn_processor
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_events import ToolCompleted, ToolStarted, TurnFailed
from kitt.domain.entities import ModelProfile
from kitt.domain.providers import FinalResponse, LLMRequest, ProviderProtocolError, ShellResponse
from kitt.domain.shell_facade import ShellFacadeError, parse_shell_response, shell_contract, shell_grammar
from kitt.domain.tool_protocol import format_tool_call_bridge
from kitt.evidence.ledger import EventLedger
from kitt.history.database import HistoryDatabase
from kitt.history.repository import HistoryRepository
from tests.test_constrained_decoding import DEFS, _capture_openai, _Gbnf, _sse


class Client:
    def __init__(self, responses, wire_format="shell"):
        self.profile = ModelProfile(backend="rustingstrata", model="fixture", supports_grammar=True,
                                    supports_json=True, context_window=16384, wire_format=wire_format)
        self.responses = iter(responses)
        self.requests = []

    def chat_stream(self, messages, **kwargs):
        self.requests.append((list(messages), kwargs))
        yield next(self.responses, FinalResponse("Done."))


def run_turn(root, client, *, ledger=None, conversation_id="conv", prompt="Read data.txt."):
    from kitt.history.service import HistoryService

    history = HistoryService(str(root), db=ledger.db, persistence_enabled=False) if ledger is not None else None
    processor = build_turn_processor(root_dir=str(root), execution_client=client,
        history_service=history,
        config=RuntimeConfig(history_enabled=False, persistence_enabled=False, semantic_mode="local"))
    try:
        for profile in processor.router.config.profiles.values():
            profile.wire_format = client.profile.wire_format
            if profile.wire_format == "shell":
                profile.backend = "rustingstrata"
                profile.supports_grammar = True
        if ledger is not None:
            processor.event_ledger = ledger
            from kitt.core.agent_runtime import install_agent_engineering

            install_agent_engineering(processor, processor.registry)
        return list(processor.run_turn(TurnCommand(conversation_id, prompt, turn_id="fixture-turn", no_history=True)))
    finally:
        processor.close()
        processor.registry.close()


@pytest.mark.parametrize("explicit", [False, True])
def test_json_actual_frozen_request_matches_pre_change_bytes(tmp_path, explicit):
    client = Client(["Done."], wire_format="json")
    if not explicit:
        del client.profile.wire_format
    run_turn(tmp_path, client, prompt="List files.")
    expected = {
        "system_prompt": "6136542e975b7d76beb07590f023c8aecf0e5074a53742bbd688e8f053a700d7",
        "tool_definitions": "a5dfdbd3307b49ca1692be396fdf158b40de89e00893aad389b9de03635fc82c",
        "native_tools": "74234e98afe7498fb5daf1f36ac2d78acc339464f950703b8c019892f982b90b",
    }
    for key, digest in expected.items():
        encoded = json.dumps(client.requests[0][1].get(key), sort_keys=True, ensure_ascii=False).encode()
        assert hashlib.sha256(encoded).hexdigest() == digest


@pytest.mark.parametrize("explicit", [False, True])
def test_json_provider_payload_matches_pre_change_bytes(monkeypatch, explicit):
    captured = _capture_openai(monkeypatch, _sse('{"operation":"repo.read","arguments":{"path":"a.py"}}'))
    settings = {"wire_format": "json"} if explicit else {}
    request = LLMRequest(model="fixture", base_url="http://localhost:1234/v1",
                         messages=[{"role": "user", "content": "Read a.py."}],
                         tool_definitions=DEFS, structured_action=True, temperature=0, **settings)
    list(OpenAIChatAdapter().stream(request))
    encoded = json.dumps(captured["payload"], sort_keys=True, ensure_ascii=False).encode()
    assert hashlib.sha256(encoded).hexdigest() == "3af44b0f8ae14f326766836b31efa7327966e792b88e19d31cc5e39c3cadef4f"


@pytest.mark.parametrize("content_type", ["text/event-stream", "application/json"])
def test_shell_http_frames_are_bounded_before_json_decoding(monkeypatch, content_type):
    _capture_openai(monkeypatch, b" " * (65536 * 8 + 1), content_type)
    request = LLMRequest(model="fixture", base_url="http://localhost:1234/v1", wire_format="shell",
                         messages=[], structured_action=True, tool_definitions=DEFS)
    with pytest.raises(ProviderProtocolError, match="Shell HTTP response exceeds the byte limit"):
        list(OpenAIChatAdapter().stream(request))


def test_shell_mapping_and_model_inputs_keep_deterministic_replay(tmp_path):
    from kitt.evidence.replay import SessionReplayService

    (tmp_path / "data.txt").write_text("hello\n")
    db = HistoryDatabase(str(tmp_path))
    repo = HistoryRepository(db)
    workspace = repo.get_or_create_workspace(str(tmp_path))
    conversation = repo.create_conversation(workspace["id"], "replay")
    ledger = EventLedger(db)
    try:
        run_turn(tmp_path, Client([ShellResponse("cat data.txt"), ShellResponse('final_response "Done."')]),
                 ledger=ledger, conversation_id=conversation["id"])
        ledger.flush()
        mapped = [event for event in ledger.events(conversation["id"]) if event.event_type == "ShellActionMapped"]
        assert len(mapped) == 1 and mapped[0].payload["operation"] == "repo.read"
        replay = SessionReplayService(ledger)
        golden = replay.save_golden(conversation["id"], "shell")
        assert replay.matches(conversation["id"], golden["fingerprint"])
        assert replay.transcript(conversation["id"])
    finally:
        db.close()


@pytest.mark.parametrize("backend", ["rustingstrata", "strata", "llamacpp", "llama.cpp"])
def test_shell_route_overrides_native_only_with_supported_grammar(backend):
    profile = ModelProfile(backend=backend, model="fixture", supports_tools=True, supports_grammar=True, wire_format="shell")
    route = select_action_route(profile, DEFS)
    assert route.kind == "shell" and route.structured
    assert select_action_route(profile, []).kind == "text"
    with pytest.raises(ProviderProtocolError):
        select_action_route(replace(profile, supports_grammar=False), DEFS)


@pytest.mark.parametrize("backend", ["ollama", "openai", "freellmapi"])
def test_unsupported_shell_provider_fails_closed(backend):
    with pytest.raises(ProviderProtocolError):
        select_action_route(ModelProfile(backend=backend, model="fixture", supports_tools=True, supports_grammar=True,
                                        wire_format="shell"), DEFS)


@pytest.mark.parametrize("raw", ['final_response null', 'final_response "ok" cat a',
                                  'final_response "\\ud800"', 'final_response ["ok"]'])
def test_invalid_final_framing_rejected(raw):
    with pytest.raises(ShellFacadeError):
        parse_shell_response(raw)


@pytest.mark.parametrize("streaming", [False, True])
def test_shell_adapter_sends_only_gbnf_and_preserves_wire_type(monkeypatch, streaming):
    body = _sse("cat data.txt") if streaming else json.dumps({"choices": [{"message": {"content": "cat data.txt"}}]}).encode()
    captured = _capture_openai(monkeypatch, body, None if streaming else "application/json")
    request = LLMRequest(model="fixture", base_url="http://localhost:1234/v1", messages=[],
                         tool_definitions=DEFS, structured_action=True, wire_format="shell")
    responses = list(OpenAIChatAdapter().stream(request))
    assert isinstance(responses[-1], ShellResponse)
    assert captured["payload"]["grammar"] == shell_grammar()
    assert "response_format" not in captured["payload"] and "tools" not in captured["payload"]


def test_shell_grammar_rejection_never_retries_as_json(monkeypatch):
    from kitt.adapters.providers.backends import openai_chat
    calls = []

    def rejected(request, timeout=None):
        calls.append(request)
        raise urllib.error.HTTPError(request.full_url, 400, "bad grammar", {}, None)

    monkeypatch.setattr(openai_chat, "secure_urlopen", rejected)
    request = LLMRequest(model="fixture", base_url="http://localhost:1234/v1", messages=[],
                         tool_definitions=DEFS, structured_action=True, wire_format="shell")
    with pytest.raises(Exception):
        list(OpenAIChatAdapter().stream(request))
    assert len(calls) == 1
    with pytest.raises(ProviderProtocolError):
        list(OllamaAdapter().stream(request))


def test_shell_stream_is_bounded_before_accumulation(monkeypatch):
    from kitt.domain.shell_facade import SPEC

    _capture_openai(monkeypatch, _sse("x" * (SPEC.max_input_bytes + 1)))
    request = LLMRequest(model="fixture", base_url="http://localhost:1234/v1", messages=[],
                         tool_definitions=DEFS, structured_action=True, wire_format="shell")
    with pytest.raises(ProviderProtocolError, match="byte limit"):
        list(OpenAIChatAdapter().stream(request))


@pytest.mark.parametrize("streaming", [False, True])
def test_typed_json_final_literal_tool_frame_has_zero_dispatch(tmp_path, monkeypatch, streaming):
    literal = format_tool_call_bridge("kitt_runtime", {"operation": "repo.list", "arguments": {}}, "literal")
    envelope = json.dumps({"operation": "final_response", "arguments": {"content": literal}})
    body = _sse(envelope) if streaming else json.dumps({"choices": [{"message": {"content": envelope}}]}).encode()
    _capture_openai(monkeypatch, body, None if streaming else "application/json")
    request = LLMRequest(model="fixture", base_url="http://localhost:1234/v1", messages=[],
                         tool_definitions=DEFS, structured_action=True)
    response = list(OpenAIChatAdapter().stream(request))[-1]
    assert isinstance(response, FinalResponse) and response == literal
    events = run_turn(tmp_path, Client([response], wire_format="json"), prompt="Explain a tool example.")
    assert not any(isinstance(event, ToolStarted) for event in events)


def test_shell_read_uses_normal_tool_receipt_and_numbered_presentation(tmp_path):
    (tmp_path / "data.txt").write_text("one\ntwo\n")
    client = Client([ShellResponse("cat -n data.txt"), ShellResponse('final_response "Done."')])
    events = run_turn(tmp_path, client)
    result = next(event for event in events if isinstance(event, ToolCompleted))
    assert result.success and result.output == "one\ntwo\n"
    assert result.metadata["content_hash"]
    assert any("1\tone\n2\ttwo" in message["content"] for message in client.requests[1][0])
    prefix = client.requests[0][1]["system_prompt"]
    assert shell_contract() in prefix and '"definitions"' not in prefix


def test_shell_injection_rejected_once_and_durably_redacted(tmp_path):
    db = HistoryDatabase(str(tmp_path))
    try:
        repository = HistoryRepository(db)
        workspace = repository.get_or_create_workspace(str(tmp_path))
        conversation = repository.create_conversation(workspace["id"], "shell")
        ledger = EventLedger(db)
        secret_body = "NEVER_PERSIST_REJECTED_HEREDOC_BODY"
        command = "cat > data.txt <<'EOF'\n" + secret_body + "\nMISSING_EOF"
        client = Client([ShellResponse(command), ShellResponse("cat a; rm -rf .")])
        events = run_turn(tmp_path, client, ledger=ledger, conversation_id=conversation["id"])
        ledger.flush()
        assert not any(isinstance(event, ToolStarted) for event in events)
        assert any(isinstance(event, TurnFailed) for event in events)
        assert len(client.requests) == 2 and not (tmp_path / "data.txt").exists()
        with db.get_connection() as connection:
            rows = connection.execute("SELECT payload_json FROM session_events WHERE event_type = ?",
                                      ("ShellActionRejected",)).fetchall()
        assert len(rows) == 2 and secret_body not in str([tuple(row) for row in rows])
    finally:
        db.close()


def test_generated_shell_grammar_covers_actions_and_opaque_finals():
    grammar = _Gbnf(shell_grammar())
    assert grammar.match("cat data.txt")
    literal = '<kitt-tool>{"name":"kitt_runtime"}</kitt-tool>'
    raw = "final_response " + json.dumps(literal)
    assert grammar.match(raw)
    assert parse_shell_response(raw) == literal
    assert isinstance(bridge_from_action_envelope(json.dumps({
        "operation": "final_response", "arguments": {"content": literal},
    })), FinalResponse)
