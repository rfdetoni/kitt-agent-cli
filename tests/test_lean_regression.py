from __future__ import annotations
from kitt.composition.turn import build_turn_processor

import hashlib
import json
import pytest


from kitt.evidence.replay import SessionReplayService
from tests.test_event_ledger_replay import _ledger


def test_all_models_use_only_the_canonical_surface():
    from kitt.domain.entities import ContextPlan
    from kitt.tools.surface_selector import ToolSurfaceSelector

    selector = ToolSurfaceSelector()
    plan = ContextPlan(enabled_tools=["read_file", "write_file", "run_command"])
    exposed = selector.select_tools(plan)
    assert type(exposed) is list
    assert exposed == ["kitt_runtime"]
    assert "write_file" not in exposed
    assert selector.select_tools(ContextPlan(enabled_tools=[])) == []


def test_replay_captures_redacted_request_bytes_schema_and_segment_order(tmp_path):
    db, ledger, conversation = _ledger(tmp_path)
    try:
        tools = [{"name": "kitt_runtime", "args": {"operation": {"enum": ["repo.read"]}}}]
        ledger.append_model_request(conversation, "turn", system_prompt="system ü",
            messages=[{"role": "user", "content": "inspect"}], tool_definitions=tools,
            context_envelope={"segments": [{"kind": "SYSTEM_INSTRUCTION"}, {"kind": "TOOL_SCHEMA"}]})
        replay = SessionReplayService(ledger)
        snapshot = replay.transcript(conversation)[0]
        raw = snapshot["request_utf8"].encode("utf-8")
        assert snapshot["request_bytes"] == len(raw)
        assert snapshot["request_sha256"] == hashlib.sha256(raw).hexdigest()
        assert json.loads(raw)["tool_definitions"] == tools
        assert snapshot["segment_order"] == ["SYSTEM_INSTRUCTION", "TOOL_SCHEMA"]
        replay.save_golden(conversation, "baseline")
        assert replay.verify_golden(conversation, "baseline")["matches"]
        ledger.append_model_request(conversation, "turn", system_prompt="changed", messages=[])
        assert not replay.verify_golden(conversation, "baseline")["matches"]
    finally:
        db.close()


def test_native_schema_prefix_stable_across_turn_plans(tmp_path):
    from kitt.core.runtime_config import RuntimeConfig

    processor = build_turn_processor(str(tmp_path), config=RuntimeConfig(persistence_enabled=False))
    try:
        read = processor._tool_definitions(["kitt_runtime"], planned_tools=["read_file"])
        write = processor._tool_definitions(["kitt_runtime"], planned_tools=["read_file", "write_file"])
        assert read == write
    finally:
        processor.close()
        processor.registry.close()


def test_native_guidance_has_one_schema_and_text_fallback_reuses_it(tmp_path):
    from kitt.core.runtime_config import RuntimeConfig
    processor = build_turn_processor(str(tmp_path), config=RuntimeConfig(persistence_enabled=False))
    try:
        native = processor._tool_instructions(["kitt_runtime"])
        assert "<kitt-tool>" not in native and "\"args\"" not in native
        assert len(native.encode()) < 2048
        fallback = processor._tool_instructions(["kitt_runtime"], native_tools=False)
        assert json.dumps(processor._tool_definitions(["kitt_runtime"]), ensure_ascii=False,
                          separators=(",", ":")) in fallback
    finally:
        processor.close()
        processor.registry.close()


def test_disclosure_is_bounded_and_does_not_grant_capabilities(tmp_path):
    from kitt.runtime.safe_runtime import SafeRuntime
    from kitt.tools.registry import ToolRegistry
    registry = ToolRegistry(root_dir=str(tmp_path))
    try:
        runtime = SafeRuntime(tmp_path, "ws", "conv", tool_registry=registry)
        result = runtime.execute("runtime.capabilities", {"operations": ["repo.write_file"]})
        assert result.success
        assert "repo.read" in result.data["operations"]
        assert result.data["disclosed"][0]["capability_permitted"] is False
        assert "path" in result.data["disclosed"][0]["arguments"]["properties"]
        assert not runtime.execute("runtime.capabilities", {"operations": ["repo.read"] * 9}).success
        assert not runtime.execute("runtime.capabilities", {"operations": ["invalid"]}).success
    finally:
        registry.close()


@pytest.mark.parametrize("response", [
    'hello.txt\n```text\nREPLACED\n```',
    '<write_file path="hello.txt">REPLACED</write_file>',
    'hello.txt\n<<<<<<< SEARCH\nORIGINAL\n=======\nREPLACED\n>>>>>>> REPLACE',
])
def test_native_tool_turn_never_interprets_prose_as_a_mutation(tmp_path, response):
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_events import ToolStarted, TurnCompleted
    from kitt.core.autonomy_policy import AutonomyPolicy
    from kitt.domain.entities import ModelProfile
    from kitt.history.service import HistoryService

    class Client:
        profile = ModelProfile(backend="local", protocol="openai-compatible", model="fixture")

        def chat_stream(self, messages, **kwargs):
            assert kwargs["tool_definitions"]
            yield response

    target = tmp_path / "hello.txt"
    target.write_text("ORIGINAL\n")
    history = HistoryService(str(tmp_path))
    conversation = history.new_conversation()
    processor = build_turn_processor(str(tmp_path), execution_client=Client(), history_service=history,
                                    config=RuntimeConfig(persistence_enabled=False))
    processor.registry.policy.autonomy = AutonomyPolicy.preset("autonomous")
    try:
        events = list(processor.run_turn(TurnCommand(conversation["id"], "Read hello.txt and report its content.")))
        assert isinstance(events[-1], TurnCompleted), events[-1]
        assert not any(isinstance(event, ToolStarted) for event in events)
        assert target.read_text() == "ORIGINAL\n"
    finally:
        processor.close()
        processor.registry.close()
        history.db.close()


def test_inline_guidance_tracks_the_execution_contract_source(monkeypatch):
    from kitt.runtime.argument_contracts import LEAN_ARGUMENT_CONTRACTS, lean_argument_guidance
    monkeypatch.delenv("KITT_PROJECT_TOOL_WIRE", raising=False)
    assert "project.probe_env: " not in lean_argument_guidance()
    monkeypatch.setenv("KITT_PROJECT_TOOL_WIRE", "1")
    guidance = lean_argument_guidance()
    for operation, contract in LEAN_ARGUMENT_CONTRACTS.items():
        schema = contract.get("oneOf", [contract])[0]
        for field in schema["properties"]:
            assert f"{field}" in guidance
        assert f"{operation}: " in guidance
    # Required fields are marked and typed, generated from the contracts.
    assert "path*:str" in guidance and "argv*:arr" in guidance
    assert 'line_mode:str' in guidance
    assert 'its only valid value is "lf"' in guidance
    assert "Examples:" in guidance
    changed = {"properties": {"sentinel_from_handler": {"type": "string"}},
               "required": ["sentinel_from_handler"]}
    monkeypatch.setitem(LEAN_ARGUMENT_CONTRACTS, "repo.read", changed)
    assert "repo.read: sentinel_from_handler*:str." in lean_argument_guidance()
