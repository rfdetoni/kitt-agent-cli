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


def test_runtime_calibrates_without_remote_tokenize_per_round(tmp_path, monkeypatch):
    from kitt.adapters.providers.client import LLMClient

    monkeypatch.setattr(LLMClient, "exact_token_counter", lambda *_: pytest.fail("unexpected tokenize probe"))
    processor = build_turn_processor(str(tmp_path), config=RuntimeConfig(persistence_enabled=False))
    try:
        ledger = processor._calibrated_token_ledger(ModelProfile("rustingstrata", "fixture"), "conversation")
        assert not ledger.has_exact_counter
        assert ledger.estimate_request("system", [{"role": "user", "content": "hello"}]) > 0
    finally:
        processor.close()
        processor.registry.close()


@pytest.mark.parametrize(("cached", "prefill"), [(90, 10), (110, None)])
def test_usage_survives_turn_callback_and_is_recorded_once(tmp_path, cached, prefill):
    from kitt.core.turn_command import TurnCommand
    from kitt.core.turn_events import TurnCompleted
    from kitt.history.service import HistoryService

    class Client:
        profile = ModelProfile(backend="local", protocol="openai-compatible", model="fixture")

        def chat_stream(self, messages, **kwargs):
            observation = {"prompt_tokens": 100, "completion_tokens": 3,
                           "prompt_tokens_details": {"cached_tokens": cached},
                           "timings": {"prompt_n": 10, "prompt_ms": 12.5}}
            kwargs["usage_callback"](observation)
            kwargs["usage_callback"](observation)
            yield "Done."

    db, events, conversation = _ledger(tmp_path)
    history = HistoryService(str(tmp_path), db=db)
    processor = build_turn_processor(str(tmp_path), execution_client=Client(), history_service=history,
                                     config=RuntimeConfig(persistence_enabled=False))
    processor.event_ledger = events
    try:
        result = list(processor.run_turn(TurnCommand(conversation, "Say done.")))
        assert isinstance(result[-1], TurnCompleted), result[-1]
        assert not processor._execution_message_snapshots
        observation = events.latest_event(conversation, "ContextCacheObserved").payload
        assert observation["prompt_tokens"] == 100
        assert observation["new_prefill_tokens"] == prefill
        assert observation["timings"]["prompt_ms"] == 12.5
        assert len(observation["request_id"]) == 32
        with db.get_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM session_events WHERE conversation_id=? AND event_type='ContextCacheObserved'", (conversation,)).fetchone()[0] == 1
    finally:
        processor.close()
        processor.registry.close()
        db.close()


def test_numeric_telemetry_does_not_exempt_credentials_from_redaction():
    from kitt.domain.redaction import redact_value
    assert redact_value({"prompt_tokens": 100, "cached_tokens": 90, "access_token": 1234,
                         "prompt_tokens_secret": 100, "input_tokens": "credential"}) == {
        "prompt_tokens": 100, "cached_tokens": 90, "access_token": "[REDACTED]",
        "prompt_tokens_secret": "[REDACTED]", "input_tokens": "[REDACTED]"}
    assert redact_value({"new_prefill_tokens": None, "access_token": None}) == {
        "new_prefill_tokens": None, "access_token": "[REDACTED]"}
