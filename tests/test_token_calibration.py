from kitt.composition.turn import build_turn_processor
import pytest

from kitt.application.token_ledger import TokenLedger
from kitt.core.runtime_config import RuntimeConfig
from kitt.domain.entities import ModelProfile
from tests.test_event_ledger_replay import _ledger


def test_measured_request_plus_estimated_new_messages():
    ledger = TokenLedger()
    messages = [{"role": "user", "content": "hello " * 60}]
    before = ledger.estimate_request("system", messages, "schema")
    factor = ledger.observe_request("system", messages, "schema", before * 2)
    assert factor == 2
    assert ledger.estimate_request("system", messages, "schema") == before * 2
    addition = {"role": "user", "content": "new tool evidence"}
    assert ledger.estimate_request("system", messages + [addition], "schema") == before * 2 + ledger.count_text(addition["content"]) + 4
    changed = [{"role": "user", "content": "evicted receipt"}]
    assert ledger.estimate_request("system", changed, "schema") == ledger.system_tokens("system") + ledger.count_text("schema") + ledger.message_tokens(changed)


@pytest.mark.parametrize("factor", [float("nan"), float("inf"), 0, 5])
def test_invalid_persisted_calibration_is_rejected(factor):
    with pytest.raises(ValueError):
        TokenLedger().configure(factor)


def test_model_calibration_is_restored_and_conversations_are_isolated(tmp_path):
    db, events, conversation = _ledger(tmp_path)
    processor = build_turn_processor(str(tmp_path), config=RuntimeConfig(persistence_enabled=False))
    processor.event_ledger = events
    profile = ModelProfile("ollama", "qwen-local")
    try:
        events.append_event(conversation, processor._calibration_event_type(profile), {"factor": 1.8})
        ledger = processor._calibrated_token_ledger(profile, conversation)
        assert ledger.calibration_factor == 1.8
        other = processor._calibrated_token_ledger(ModelProfile("ollama", "other"), conversation)
        assert other is not ledger and other.calibration_factor == 1
        assert processor._calibrated_token_ledger(profile, "another-conversation") is not ledger
        assert processor._calibrated_token_ledger(profile, conversation) is ledger
    finally:
        processor.close()
        processor.registry.close()
        db.close()
