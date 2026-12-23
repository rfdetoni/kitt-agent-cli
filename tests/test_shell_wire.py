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
from kitt.core.turn_events import TextDelta, ToolCompleted, ToolStarted, TurnFailed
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
        response = next(self.responses, FinalResponse("Done."))
        if isinstance(response, ShellResponse):
            text = str(response)
            try:
                value = json.loads(text)
            except ValueError:
                value = None
            if not isinstance(value, dict) or set(value) != {"type", "content"}:
                if text.startswith('final_response "'):
                    response = ShellResponse(json.dumps({"type": "final", "content": json.loads(text[15:])}))
                else:
                    response = ShellResponse(json.dumps({"type": "shell", "content": text}))
        yield response


@pytest.fixture
def shell_execution(monkeypatch):
    from kitt.core.autonomy_policy import AutonomyPolicy
    from kitt.security.execution_sandbox import ExecutionSandbox, SandboxPlan, shell_pipeline_argv
    from kitt.tools.policy_engine import PolicyEngine
    from kitt.tools.process_runner import ProcessRunner

    real_run = ProcessRunner.run
    def run_in_test_workspace(self, argv, **kwargs):
        kwargs.update(sandbox_profile="full-access", require_strong_sandbox=False,
                      prefer_docker_toolchain=False)
        return real_run(self, argv, **kwargs)
    monkeypatch.setattr(ExecutionSandbox, "is_strong_available", lambda *args: True)
    monkeypatch.setattr(ExecutionSandbox, "plan", lambda self, argv, cwd, **kw:
                        SandboxPlan(shell_pipeline_argv(argv), kw.get("profile", "workspace-write"),
                                    "test", True, True, cwd))
    monkeypatch.setattr(ProcessRunner, "run", run_in_test_workspace)
    original_init = PolicyEngine.__init__
    def autonomous_policy(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.autonomy = AutonomyPolicy.preset("autonomous")
    monkeypatch.setattr(PolicyEngine, "__init__", autonomous_policy)


def run_turn(root, client, *, ledger=None, conversation_id="conv", prompt="Read data.txt.", completion_check=None, command=None, small_model=False, install_guard=False):
    from kitt.history.service import HistoryService

    history = HistoryService(str(root), db=ledger.db, persistence_enabled=False) if ledger is not None else None
    processor = build_turn_processor(root_dir=str(root), execution_client=client,
        history_service=history,
        config=RuntimeConfig(history_enabled=False, persistence_enabled=False, semantic_mode="local"))
    if processor.registry.process_manager is None:
        from kitt.runtime.process_lifecycle import ManagedProcessManager
        processor.registry.process_manager = ManagedProcessManager(
            processor.registry.process_runner, processor.registry, workspace_id=processor.workspace_id)
    try:
        for profile in processor.router.config.profiles.values():
            profile.wire_format = client.profile.wire_format
            if small_model:
                profile.tier = "tiny"
            if profile.wire_format == "shell":
                profile.backend = "rustingstrata"
                profile.supports_grammar = True
        if ledger is not None:
            processor.event_ledger = ledger
            from kitt.core.agent_runtime import install_agent_engineering

            install_agent_engineering(processor, processor.registry)
        if install_guard:
            from kitt.core.completion_guard import install_completion_guard
            install_completion_guard(processor, processor.registry)
        if completion_check is not None:
            processor._host_completion_check = completion_check
        run_command = command or TurnCommand(conversation_id, prompt, turn_id="fixture-turn", no_history=True)
        return list(processor.run_turn(run_command))
    finally:
        processor.close()
        processor.registry.close()


def test_json_actual_frozen_request_matches_pre_change_bytes(tmp_path):
    client = Client(["Done."], wire_format="json")
    run_turn(tmp_path, client, prompt="List files.")
    expected = {
        "system_prompt": "e1989598456692605dcb9b4f16bf556fea04bba1e15a2617360349a04bd6bbe5",
        "tool_definitions": "a5dfdbd3307b49ca1692be396fdf158b40de89e00893aad389b9de03635fc82c",
        "native_tools": "74234e98afe7498fb5daf1f36ac2d78acc339464f950703b8c019892f982b90b",
    }
    for key, digest in expected.items():
        encoded = json.dumps(client.requests[0][1].get(key), sort_keys=True, ensure_ascii=False).encode()
        assert hashlib.sha256(encoded).hexdigest() == digest


def test_default_model_profile_uses_shell_first_contract(tmp_path):
    default_profile = ModelProfile(backend="rustingstrata", model="fixture", supports_grammar=True)
    assert default_profile.wire_format == "shell"
    client = Client([ShellResponse('final_response "Done."')], wire_format="shell")
    run_turn(tmp_path, client, prompt="Create out.txt using shell.")
    prefix = client.requests[0][1]["system_prompt"]
    assert shell_contract() in prefix and '"definitions"' not in prefix


def test_successful_pipeline_warns_model_status_may_hide_failure(tmp_path, shell_execution):
    client = Client([ShellResponse("printf result | cat"), ShellResponse('final_response "Done."')])
    events = run_turn(tmp_path, client, prompt="Inspect the command result.")
    assert any(isinstance(event, ToolCompleted) and event.success for event in events)
    assert len(client.requests) >= 2
    assert any("[KITT PIPELINE STATUS]" in message.get("content", "")
               for message in client.requests[1][0])


def test_upstream_failure_reaches_model_after_pipeline(tmp_path, shell_execution, monkeypatch):
    import os
    # Real external executable; no network or npm required. The failure
    # matches the operator's npx log and is merged into stdout by the pipe.
    npx = tmp_path / "npx"
    npx.write_text("#!/bin/sh\nprintf '%s\\n' 'npm error code EAI_AGAIN' >&2\nexit 7\n")
    npx.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    client = Client([
        ShellResponse("npx -y @angular/cli@21 --version 2>&1 | tail -20"),
        ShellResponse('final_response "Blocked."'),
    ])
    events = run_turn(tmp_path, client, prompt="Execute Angular CLI version check.")
    result = next(event for event in events if isinstance(event, ToolCompleted))
    assert not result.success
    assert result.metadata["returncode"] == 7
    assert "EAI_AGAIN" in result.output
    assert any("EAI_AGAIN" in message.get("content", "") for message in client.requests[1][0])


def test_early_reader_pipeline_has_clear_non_success_hint(tmp_path, shell_execution):
    import shutil

    if shutil.which("yes") is None:
        pytest.skip("POSIX yes unavailable")
    client = Client([ShellResponse("yes | head -1"), ShellResponse('final_response "Done."')])
    events = run_turn(tmp_path, client, prompt="Inspect the command result.")
    result = next(event for event in events if isinstance(event, ToolCompleted))
    assert result.metadata["returncode"] == 141
    assert not result.success
    assert any("[KITT PIPELINE SIGPIPE]" in message.get("content", "")
               for message in client.requests[1][0])


@pytest.mark.parametrize("explicit", [False, True])
def test_json_provider_payload_matches_current_operation_catalog(monkeypatch, explicit):
    captured = _capture_openai(monkeypatch, _sse('{"operation":"repo.read","arguments":{"path":"a.py"}}'))
    settings = {"wire_format": "json"} if explicit else {}
    request = LLMRequest(model="fixture", base_url="http://localhost:1234/v1",
                         messages=[{"role": "user", "content": "Read a.py."}],
                         tool_definitions=DEFS, structured_action=True, temperature=0, **settings)
    list(OpenAIChatAdapter().stream(request))
    encoded = json.dumps(captured["payload"], sort_keys=True, ensure_ascii=False).encode()
    assert hashlib.sha256(encoded).hexdigest() == "6994f0fe06068b5293b65c0b85c4b44308af284dd611072718f17d278ac56022"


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
        assert len(mapped) == 1 and mapped[0].payload["operation"] == "process.run"
        replay = SessionReplayService(ledger)
        golden = replay.save_golden(conversation["id"], "shell")
        assert replay.matches(conversation["id"], golden["fingerprint"])
        assert replay.transcript(conversation["id"])
    finally:
        db.close()


@pytest.mark.parametrize("backend", ["rustingstrata", "strata", "llamacpp", "llama.cpp"])
def test_shell_route_overrides_native_only_with_supported_grammar(backend):
    from kitt.domain.shell_facade import shell_envelope_schema

    profile = ModelProfile(backend=backend, model="fixture", supports_tools=True, supports_grammar=True, wire_format="shell")
    route = select_action_route(profile, DEFS)
    assert route.kind == "shell" and route.structured and route.schema is None
    assert select_action_route(profile, []).kind == "text"
    schema_route = select_action_route(replace(profile, supports_grammar=False, supports_json=True), DEFS)
    assert schema_route.kind == "shell" and schema_route.schema == shell_envelope_schema()
    assert select_action_route(replace(profile, supports_grammar=False, supports_json=False), DEFS).kind == "native"


@pytest.mark.parametrize("backend", ["ollama", "openai", "freellmapi"])
def test_shell_route_adapts_by_capability_and_rejects_invalid_wire_format(backend):
    from kitt.domain.shell_facade import shell_envelope_schema

    ollama_route = select_action_route(
        ModelProfile(backend="ollama", model="fixture", supports_tools=True, supports_grammar=False, wire_format="shell"),
        DEFS,
    )
    assert ollama_route.kind == "shell" and ollama_route.schema == shell_envelope_schema()
    openai_json_route = select_action_route(
        ModelProfile(backend="openai", model="fixture", supports_tools=True, supports_json=True, supports_grammar=False, wire_format="shell"),
        DEFS,
    )
    assert openai_json_route.kind == "shell" and openai_json_route.schema == shell_envelope_schema()
    unconstrained_route = select_action_route(
        ModelProfile(backend="freellmapi", model="fixture", supports_tools=True, supports_json=False, supports_grammar=False, wire_format="shell"),
        DEFS,
    )
    assert unconstrained_route.kind != "shell"
    with pytest.raises(ProviderProtocolError):
        select_action_route(ModelProfile(backend=backend, model="fixture", wire_format="bogus"), DEFS)


@pytest.mark.parametrize("raw", ['final_response null', 'final_response "ok" cat a',
                                  'final_response "\\ud800"', 'final_response ["ok"]'])
def test_nonfinal_prefix_is_passed_to_shell(raw):
    envelope = json.dumps({"type": "shell", "content": raw})
    assert parse_shell_response(envelope).arguments["argv"] == ["sh", "-c", raw]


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


def test_shell_read_uses_normal_tool_receipt_and_numbered_presentation(tmp_path, shell_execution):
    (tmp_path / "data.txt").write_text("one\ntwo\n")
    client = Client([ShellResponse("cat -n data.txt"), ShellResponse('final_response "Done."')])
    events = run_turn(tmp_path, client, prompt="Read data.txt.")
    result = next(event for event in events if isinstance(event, ToolCompleted))
    assert result.success
    assert any("one" in message["content"] and "two" in message["content"]
               for message in client.requests[1][0])
    prefix = client.requests[0][1]["system_prompt"]
    assert shell_contract() in prefix and '"definitions"' not in prefix


def test_invalid_shell_encoding_rejected_and_body_redacted(tmp_path):
    db = HistoryDatabase(str(tmp_path))
    try:
        repository = HistoryRepository(db)
        workspace = repository.get_or_create_workspace(str(tmp_path))
        conversation = repository.create_conversation(workspace["id"], "shell")
        ledger = EventLedger(db)
        secret = "NEVER_PERSIST_REJECTED_HEREDOC_BODY"
        command = "printf safe\n" + secret + "\x00"
        client = Client([ShellResponse(command), ShellResponse('final_response "Done."')])
        events = run_turn(tmp_path, client, ledger=ledger, conversation_id=conversation["id"])
        ledger.flush()
        assert not any(isinstance(event, ToolStarted) for event in events)
        rejected = [event.payload for event in ledger.events(conversation["id"]) if event.event_type == "ShellActionRejected"]
        assert len(rejected) == 1 and secret not in json.dumps(rejected)
    finally:
        db.close()



def test_generated_shell_grammar_covers_actions_and_opaque_finals():
    grammar = _Gbnf(shell_grammar())
    assert grammar.match(json.dumps({"type": "shell", "content": "cat data.txt"}))
    literal = '<kitt-tool>{"name":"kitt_runtime"}</kitt-tool>'
    raw = json.dumps({"type": "final", "content": literal})
    assert grammar.match(raw)
    assert parse_shell_response(raw) == literal
    assert isinstance(bridge_from_action_envelope(json.dumps({
        "operation": "final_response", "arguments": {"content": literal},
    })), FinalResponse)


@pytest.mark.parametrize("streaming", [False, True])
def test_shell_final_response_emits_text_delta_without_tool_dispatch(tmp_path, monkeypatch, streaming):
    literal = '<kitt-tool>{"name":"kitt_runtime","arguments":{"operation":"repo.list"}}</kitt-tool>'
    raw = json.dumps({"type": "final", "content": literal})
    body = _sse(raw) if streaming else json.dumps({"choices": [{"message": {"content": raw}}]}).encode()
    _capture_openai(monkeypatch, body, None if streaming else "application/json")
    request = LLMRequest(model="fixture", base_url="http://localhost:1234/v1", messages=[],
                         tool_definitions=DEFS, structured_action=True, wire_format="shell")
    response = list(OpenAIChatAdapter().stream(request))[-1]
    assert isinstance(response, ShellResponse)
    events = run_turn(tmp_path, Client([response], wire_format="shell"), prompt="Explain a tool.")
    assert not any(isinstance(event, ToolStarted) for event in events)
    assert "".join(event.delta for event in events if isinstance(event, TextDelta)) == literal


def test_nonstream_empty_shell_response_and_sse_total_limit(monkeypatch):
    _capture_openai(monkeypatch, json.dumps({"choices": [{"message": {"content": ""}}]}).encode(), "application/json")
    request = LLMRequest(model="fixture", base_url="http://localhost:1234/v1", messages=[],
                         tool_definitions=DEFS, structured_action=True, wire_format="shell")
    responses = list(OpenAIChatAdapter().stream(request))
    assert responses == [ShellResponse("")]

    small_chunk = b'data: {"choices":[{"delta":{"content":""}}]}\n\n'
    repeat = (65536 * 64 // len(small_chunk)) + 2
    _capture_openai(monkeypatch, small_chunk * repeat, "text/event-stream")
    with pytest.raises(ProviderProtocolError, match="Shell HTTP response exceeds the byte limit"):
        list(OpenAIChatAdapter().stream(request))


def test_shell_ledger_binds_execution_and_redacts_script(tmp_path, shell_execution):
    db = HistoryDatabase(str(tmp_path))
    try:
        repository = HistoryRepository(db)
        workspace = repository.get_or_create_workspace(str(tmp_path))
        conversation = repository.create_conversation(workspace["id"], "ledger")
        ledger = EventLedger(db)
        secret = "sk-1234567890abcdef123456"
        script = f"printf '%s' '{secret}' > out.txt"
        client = Client([ShellResponse(script), ShellResponse('final_response "Done."')])
        run_turn(tmp_path, client, ledger=ledger, conversation_id=conversation["id"],
                 prompt="Create out.txt using shell.")
        ledger.flush()
        mapped = [event.payload for event in ledger.events(conversation["id"]) if event.event_type == "ShellActionMapped"]
        assert len(mapped) == 1
        assert mapped[0]["dialect_version"] == "kitt-shell/v3"
        assert mapped[0]["execution_id"] and mapped[0]["arguments_digest"]
        assert secret not in json.dumps(mapped[0])
        assert mapped[0]["arguments"]["script_bytes"] == len(script.encode())
        assert (tmp_path / "out.txt").read_text() == secret
    finally:
        db.close()



def test_shell_mode_skips_json_schema_in_calibration(tmp_path):
    from kitt.composition.turn import build_turn_processor

    calls = []
    class _Ledger:
        def set_exact_counter(self, fn): pass
        def estimate_request(self, s, m, sc): return 10
        def total_input_tokens(self, s, m): return 10
        def observe_request(self, system_prompt, messages, schema_text, measured):
            calls.append(schema_text)
            return 1.0

    class _UsageClient(Client):
        def chat_stream(self, messages, **kwargs):
            kwargs["usage_callback"]({"prompt_tokens": 50, "completion_tokens": 5})
            return super().chat_stream(messages, **kwargs)

    client = _UsageClient([ShellResponse('final_response "ok"')])
    processor = build_turn_processor(root_dir=str(tmp_path), execution_client=client,
                                     config=RuntimeConfig(history_enabled=False, persistence_enabled=False, semantic_mode="local"))
    try:
        for profile in processor.router.config.profiles.values():
            profile.wire_format = "shell"
            profile.backend = "rustingstrata"
            profile.supports_grammar = True
        processor._calibration_ledgers[("conv", processor._calibration_event_type(client.profile))] = _Ledger()
        list(processor.run_turn(TurnCommand("conv", "hi", turn_id="t1", no_history=True)))
        assert calls == [""]
    finally:
        processor.close()
        processor.registry.close()


def test_shell_small_local_guidance_and_discovery_checkpoint(tmp_path):
    (tmp_path / "data.txt").write_text("hello\n")
    client = Client([ShellResponse('final_response "ok"')], wire_format="shell")
    client.profile.context_window = 8192
    processor = build_turn_processor(root_dir=str(tmp_path), execution_client=client,
                                     config=RuntimeConfig(history_enabled=False, persistence_enabled=False, semantic_mode="local"))
    try:
        for profile in processor.router.config.profiles.values():
            profile.wire_format = "shell"
            profile.backend = "rustingstrata"
            profile.supports_grammar = True
            profile.context_window = 8192
        list(processor.run_turn(TurnCommand("conv", "Read data.txt.", turn_id="t1", no_history=True)))
    finally:
        processor.close()
        processor.registry.close()
    live_messages = "\n".join(m["content"] for m in client.requests[0][0])
    assert '{"actions":' not in live_messages
    prefix = client.requests[0][1]["system_prompt"]
    assert shell_contract(compact=True) in prefix
    assert '{"type":"final","content":"summary"}' not in live_messages
    assert 'git status --short' not in live_messages
    assert '"content":"hello\\n"' in live_messages
    assert '"content_hash":' not in live_messages
    assert '"trust":"WORKSPACE_DATA"' in live_messages
    assert len(shell_contract(compact=True)) < len(shell_contract())

    from kitt.core.turn_tool_helpers import _tool_feedback_suffix

    shell_cp = _tool_feedback_suffix(4, 6, "repo.read", shell_wire=True)
    assert "flow.execute" not in shell_cp and "repo.batch_read" not in shell_cp
    assert '{"type":"final"' in shell_cp

    json_cp = _tool_feedback_suffix(4, 6, "repo.read")
    assert "flow.execute" in json_cp


def test_fenced_read_is_not_rewritten_as_a_different_command(tmp_path, shell_execution):
    (tmp_path / "data.txt").write_text("hello\n")
    client = Client([ShellResponse("```command_that_does_not_exist```"), ShellResponse('final_response "Done."')])
    events = run_turn(tmp_path, client)
    assert len(client.requests) == 2
    assert len([event for event in events if isinstance(event, ToolStarted)]) == 1
    assert not next(event for event in events if isinstance(event, ToolCompleted)).success


@pytest.mark.parametrize("raw", [
    "Here is a command:\n```bash\ncat data.txt\n```",
    "```bash\ncat a; cat b\n```",
    "```bash\ncat a\ncat b\n```",
    "```bash\ncat ../outside\n```",
    "```bash\ncat a\n```\nExtra text",
    "```bash\ncat > data.txt <<'EOF'\nhello\nEOF\n```",
    "```bash\nfinal_response \"cat data.txt\"\n```",
])
def test_shell_read_rescue_refuses_ambiguous_or_unsafe_action(raw):
    from kitt.domain.shell_facade import rescue_shell_read
    assert rescue_shell_read(raw) is None


def test_invalid_shell_responses_have_a_turn_cap(tmp_path):
    client = Client([ShellResponse("\x00"), ShellResponse("\x00"), ShellResponse("\x00")])
    events = run_turn(tmp_path, client)
    assert any(isinstance(event, TurnFailed) for event in events)
    assert not any(isinstance(event, ToolStarted) for event in events)



def test_shell_completion_validation_retries_inside_same_turn_without_emitting_rejected_final(tmp_path, shell_execution):
    from kitt.core.turn_events import TurnCompleted
    (tmp_path / "data.txt").write_text("hello")
    results = iter(["AssertionError: expected 5", None])
    client = Client([
        ShellResponse("cat data.txt"),
        ShellResponse('final_response "Premature."'),
        ShellResponse("head data.txt"),
        ShellResponse('final_response "Verified."'),
    ])
    events = run_turn(tmp_path, client, completion_check=lambda cmd: next(results))
    assert len(client.requests) == 4
    assert "AssertionError: expected 5" in str(client.requests[2][0])
    assert "Premature." not in "".join(event.delta for event in events if isinstance(event, TextDelta))
    assert isinstance(events[-1], TurnCompleted)


def test_identical_read_with_stderr_merge_stops_before_round_budget(tmp_path, shell_execution):
    from kitt.core.turn_events import TurnBlocked

    (tmp_path / "data.txt").write_text("abc")
    command = "find . -name data.txt 2>&1; echo '==='; find . -name data.txt -ls 2>&1"
    client = Client([ShellResponse(command)] * 12)
    events = run_turn(tmp_path, client, prompt="Locate the data file in the workspace.")
    assert len(client.requests) == 3
    assert any(isinstance(e, TurnBlocked) and "repeated unchanged host outcomes" in e.reason
               for e in events)


def test_contract_shell_stops_after_the_first_unchanged_probe_in_a_new_turn(tmp_path, shell_execution):
    from kitt.core.progress_tracker import CROSS_TURN_STALL_REASON, CrossTurnProgress
    from kitt.core.turn_events import TurnBlocked

    (tmp_path / "data.txt").write_text("original\n")
    probe = ShellResponse("find . -name data.txt 2>/dev/null; cat data.txt 2>&1")
    finish = ShellResponse('final_response "Done."')
    history = CrossTurnProgress()
    cmd = TurnCommand("conv", "Locate data.txt", no_history=True, progress_history=history)
    first = Client([probe, probe, finish])
    events = run_turn(tmp_path, first, command=cmd)
    assert len(first.requests) == 3
    assert "[KITT UNCHANGED OBSERVATION]" in str(first.requests[2][0])
    assert "perform the pending edit or validation" in str(first.requests[2][0])
    assert not any(isinstance(event, TurnBlocked) for event in events)

    previous = CrossTurnProgress(history.snapshot())
    second = Client([probe, finish])
    cmd = TurnCommand("conv", "Continue locating data.txt", no_history=True, progress_history=previous)
    events = run_turn(tmp_path, second, command=cmd)
    assert len(second.requests) == 1
    assert any(isinstance(event, ToolCompleted) and event.success for event in events)
    assert any(isinstance(event, TurnBlocked) and event.reason == CROSS_TURN_STALL_REASON for event in events)

    (tmp_path / "data.txt").write_text("new evidence\n")
    fresh = Client([probe, finish])
    cmd = TurnCommand("conv", "Inspect the updated data.txt", no_history=True, progress_history=previous)
    events = run_turn(tmp_path, fresh, command=cmd)
    assert len(fresh.requests) == 2
    assert not any(isinstance(event, TurnBlocked) for event in events)


def test_small_shell_rejects_read_only_completion_for_mutation(tmp_path, shell_execution):
    from kitt.core.turn_events import TurnBlocked

    (tmp_path / "data.txt").write_text("original")
    client = Client([ShellResponse("cat"), ShellResponse('final_response "Done."')] +
                    [ShellResponse('final_response "Done."')] * 4)
    events = run_turn(tmp_path, client, prompt="Modify the file data.txt to contain updated.", small_model=True)
    assert (tmp_path / "data.txt").read_text() == "original"
    assert isinstance(events[-1], TurnBlocked)
    assert "[KITT READ TARGET MISSING]" in str(client.requests[1][0])
    assert "[KITT COMPLETION BLOCKED]" in str(client.requests[2][0])
    assert "Done." not in "".join(e.delta for e in events if isinstance(e, TextDelta))
    assert len(client.requests) == 4


def test_small_shell_recovers_from_premature_completion(tmp_path, shell_execution):
    from kitt.core.turn_events import TurnCompleted

    path = tmp_path / "data.txt"
    path.write_text("original")
    client = Client([
        ShellResponse("cat data.txt"),
        ShellResponse('final_response "Done."'),
        ShellResponse("printf updated > data.txt"),
        ShellResponse('final_response "Updated."'),
    ])
    events = run_turn(tmp_path, client, prompt="Modify the file data.txt to contain updated.", small_model=True)
    assert isinstance(events[-1], TurnCompleted)
    assert path.read_text() == "updated"
    assert len(client.requests) == 4


def test_small_shell_trusted_completion_check_can_accept_no_change(tmp_path, shell_execution):
    from kitt.core.turn_events import TurnCompleted

    path = tmp_path / "data.txt"
    path.write_text("updated")
    client = Client([ShellResponse('final_response "Already correct."')])
    events = run_turn(tmp_path, client, prompt="Modify the file data.txt to contain updated.",
                      completion_check=lambda _cmd: None if path.read_text() == "updated" else "wrong", small_model=True)
    assert isinstance(events[-1], TurnCompleted)
    assert len(client.requests) == 1


def test_small_shell_retries_empty_final_response(tmp_path, shell_execution):
    from kitt.core.turn_events import TurnCompleted

    client = Client([
        ShellResponse('{"type":"final","content":""}'),
        ShellResponse('{"type":"final","content":"Answer."}'),
    ])
    events = run_turn(tmp_path, client, prompt="Answer directly.", small_model=True)
    assert isinstance(events[-1], TurnCompleted)
    assert events[-1].response == "Answer."
    assert "final answer was empty" in str(client.requests[1][0])
    assert len(client.requests) == 2


def test_small_shell_outer_guard_accepts_observed_target_change(tmp_path, shell_execution):
    from kitt.core.turn_events import TurnCompleted

    path = tmp_path / "data.txt"
    path.write_text("original")
    client = Client([
        ShellResponse("printf updated > data.txt"),
        ShellResponse('final_response "Updated."'),
    ])
    events = run_turn(tmp_path, client, prompt="Modify the file data.txt to contain updated.",
                      small_model=True, install_guard=True)
    assert path.read_text() == "updated"
    assert isinstance(events[-1], TurnCompleted)
    assert "".join(e.delta for e in events if isinstance(e, TextDelta)) == "Updated."
    assert len(client.requests) == 2


def test_small_shell_outer_guard_does_not_certify_unrelated_shell_effect(tmp_path, shell_execution):
    from kitt.core.turn_events import TurnCompleted

    path = tmp_path / "data.txt"
    path.write_text("original")
    client = Client([
        ShellResponse("printf unrelated > other.txt"),
        ShellResponse('final_response "Updated."'),
    ])
    events = run_turn(tmp_path, client, prompt="Modify the file data.txt to contain updated.",
                      small_model=True, install_guard=True)
    assert path.read_text() == "original"
    assert (tmp_path / "other.txt").read_text() == "unrelated"
    assert not any(isinstance(e, TurnCompleted) for e in events)
    assert "Updated." not in "".join(e.delta for e in events if isinstance(e, TextDelta))
    assert "[KITT EXECUTION REQUIRED]" in client.requests[2][0][-1]["content"]
    assert "shell action" in client.requests[2][0][-1]["content"]
    assert "repo.write_file" not in client.requests[2][0][-1]["content"]
    assert any(message.get("content") == '{"type":"final","content":"Updated."}'
               for message in client.requests[2][0] if message["role"] == "assistant")


@pytest.mark.parametrize("required_type", ["shell", "replace"])
def test_recovery_wire_narrows_type_without_changing_normal_contract(monkeypatch, required_type):
    from kitt.domain.shell_facade import shell_envelope_schema

    grammar = shell_grammar(required_type=required_type)
    for candidate in ("shell", "final", "replace"):
        raw = json.dumps({"type": candidate, "content": "corrected code"})
        assert _Gbnf(grammar).match(raw) is (candidate == required_type)
    assert shell_envelope_schema(required_type=required_type)["properties"]["type"]["enum"] == [required_type]
    assert _Gbnf(shell_grammar()).match('{"type":"final","content":"OK"}')
    captured = _capture_openai(monkeypatch, _sse(json.dumps({"type": required_type, "content": "corrected code"})))
    request = LLMRequest(model="fixture", base_url="http://localhost:1234/v1", messages=[],
                         tool_definitions=DEFS, structured_action=True, wire_format="shell",
                         request_metadata={"shell_response_type": required_type})
    assert isinstance(list(OpenAIChatAdapter().stream(request))[-1], ShellResponse)
    assert captured["payload"]["grammar"] == grammar


def test_tiny_single_file_repair_uses_host_hash_and_original_validation(tmp_path, shell_execution):
    import ast
    from kitt.core.turn_events import TurnCompleted

    path = tmp_path / "calc.py"
    before = "def add(a,b):\n    return a-b\n"
    after = "def add(a,b):\n    return a+b\n"
    path.write_text(before)
    client = Client([
        ShellResponse('final_response "The corrected expression is a+b."'),
        ShellResponse(json.dumps({"type": "replace", "content": after})),
        ShellResponse('final_response "Updated."'),
    ])
    def verify(_):
        try:
            correct = ast.dump(ast.parse(path.read_text())) == ast.dump(ast.parse(after))
        except SyntaxError:
            correct = False
        return None if correct else "Expected addition"

    events = run_turn(tmp_path, client, prompt="Fix calc.py to add rather than subtract. Keep tests unchanged.",
                      small_model=True, completion_check=verify)
    assert isinstance(events[-1], TurnCompleted)
    assert path.read_text() != before and verify(None) is None
    assert len(client.requests) == 3
    assert client.requests[1][1]["request_metadata"]["shell_response_type"] == "replace"
    assert len(client.requests[1][0]) == 1 and "Expected addition" in client.requests[1][0][0]["content"]
    assert "content_hash" not in client.requests[1][0][0]["content"]
    assert "shell_response_type" not in client.requests[2][1]["request_metadata"]
    writes = [event for event in events if isinstance(event, ToolStarted)]
    assert len(writes) == 1
    assert writes[0].args["operation"] == "repo.write_file"
    assert writes[0].args["arguments"]["expected_content_hash"] == hashlib.sha256(before.encode()).hexdigest()


def test_legacy_placeholder_is_never_run_as_tiny_workspace_edit(tmp_path, shell_execution):
    from kitt.core.turn_events import TurnCompleted

    path = tmp_path / "data.txt"
    path.write_text("original")
    client = Client([ShellResponse("script"), ShellResponse("printf updated > data.txt"),
                     ShellResponse('final_response "Updated."')])
    events = run_turn(tmp_path, client, prompt="Modify the file data.txt to contain updated.", small_model=True)
    assert isinstance(events[-1], TurnCompleted)
    assert path.read_text() == "updated"
    assert not (tmp_path / "typescript").exists()
    assert "bare placeholder" in str(client.requests[1][0])
    assert len([e for e in events if isinstance(e, ToolStarted)]) == 1


def test_tiny_repair_cannot_overwrite_concurrent_user_edit(tmp_path, shell_execution):
    from kitt.core.turn_events import TurnCompleted

    path = tmp_path / "calc.py"
    path.write_text("def add(a,b):\n    return a-b\n")
    user_edit = "# user edit\ndef add(a,b):\n    return a-b\n"
    class ConcurrentClient(Client):
        def chat_stream(self, messages, **kwargs):
            if kwargs.get("request_metadata", {}).get("shell_response_type") == "replace":
                path.write_text(user_edit)
            yield from super().chat_stream(messages, **kwargs)
    client = ConcurrentClient([
        ShellResponse('final_response "Fixed."'),
        ShellResponse('{"type":"replace","content":"def add(a,b): return a+b\\n"}'),
        ShellResponse('final_response "Fixed."'),
        ShellResponse('final_response "Fixed."'),
    ])
    events = run_turn(tmp_path, client, prompt="Fix calc.py to add rather than subtract.", small_model=True,
                      completion_check=lambda _: "Expected addition")
    assert path.read_text() == user_edit
    assert not any(isinstance(event, TurnCompleted) for event in events)
    assert any(isinstance(event, ToolCompleted) and not event.success for event in events)
    assert sum(kw.get("request_metadata", {}).get("shell_response_type") == "replace" for _, kw in client.requests) == 1


def test_tiny_repair_schema_route_uses_host_selected_type(tmp_path, monkeypatch):
    from kitt.adapters.providers.client import LLMClient
    from kitt.adapters.providers.endpoint_security import ProviderEndpointTrustStore
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    ProviderEndpointTrustStore().trust("local", "http://127.0.0.1:1234/v1")
    raw = '{"type":"replace","content":"pass"}'
    captured = _capture_openai(monkeypatch, _sse(raw))
    client = LLMClient(ModelProfile(backend="local", protocol="openai-compatible", base_url="http://127.0.0.1:1234/v1",
                      model="fixture", supports_json=True, supports_grammar=False, context_window=4096,
                      wire_format="shell"))
    try:
        messages = [{"role":"user","content":"Repair the selected file."}]
        reply = list(client.chat_stream(messages, tool_definitions=DEFS,
                                        request_metadata={"shell_response_type": "replace"}))
        assert isinstance(reply[-1], ShellResponse)
        assert captured["payload"]["response_format"]["json_schema"]["schema"]["properties"]["type"]["enum"] == ["replace"]
    finally:
        client.close()
