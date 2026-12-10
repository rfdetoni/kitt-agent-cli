from __future__ import annotations

import hashlib
import json

import pytest

from kitt.evidence.replay import SessionReplayService
from tests.test_event_ledger_replay import _ledger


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


@pytest.mark.xfail(strict=True, reason="P1.3: schema currently depends on per-turn planned tools")
def test_native_schema_prefix_stable_across_turn_plans(tmp_path):
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.core.turn_processor import TurnProcessor

    processor = TurnProcessor(str(tmp_path), config=RuntimeConfig(persistence_enabled=False))
    try:
        read = processor._tool_definitions(["kitt_runtime"], planned_tools=["read_file"])
        write = processor._tool_definitions(["kitt_runtime"], planned_tools=["read_file", "write_file"])
        assert read == write
    finally:
        processor.close()
        processor.registry.close()
