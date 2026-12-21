"""Regression coverage for aggregated streaming diagnostics."""
import hashlib
import json
from datetime import datetime, timezone

from kitt.adapters.observability.logging import sanitize_value
from kitt.adapters.providers.client import _StreamingTraceSummary
from kitt.interface.cli.operations import collect_incidents


def test_stream_summary_hashes_once(monkeypatch):
    real = hashlib.sha256
    calls = []

    def counted(data):
        calls.append(data)
        return real(data)

    monkeypatch.setattr(hashlib, "sha256", counted)
    summary = _StreamingTraceSummary()
    summary.update("Olá")
    summary.update("!")
    assert not calls
    summary.usage.update({
        "timings": {"prompt_ms": 5, "predicted_ms": 100, "predicted_n": 2},
        "prompt_tokens_details": {"cached_tokens": 19},
    })
    metrics = sanitize_value(summary.summary())
    assert calls == ["Olá!".encode()]
    assert metrics["sha256"] == real("Olá!".encode()).hexdigest()
    assert metrics["bytes"] == 5 and metrics["chunk_count"] == 2
    assert metrics["prefill_ms"] == 5 and metrics["decode_ms"] == 100
    assert metrics["tokens_per_second"] == 20 and metrics["cached_tokens"] == 19
    assert sanitize_value("credential", "cached_tokens") == "[REDACTED]"


def test_incident_reconstructs_aggregated_stream(tmp_path, monkeypatch):
    path = tmp_path / "kitt.log"
    monkeypatch.setenv("KITT_LOG_FILE", str(path))
    events = [
        {"event": "llm.request", "session_key": "my-session"},
        {"event": "llm.response.complete", "session_key": "my-session",
         "chunk_count": 580, "bytes": 2413, "outcome": "success", "ttft_ms": 221},
    ]
    path.write_text("\n".join(json.dumps({
        "ts": f"2026-12-21T12:00:0{i}Z", "level": "TRACE", "extra_data": event,
    }) for i, event in enumerate(events)))
    incident = collect_incidents(str(tmp_path), session="my-session",
                                 now=datetime(2026, 12, 21, 12, 1, tzinfo=timezone.utc))
    assert [item["event"] for item in incident] == ["llm.request", "llm.response.complete"]
    assert json.loads(incident[1]["detail"])["chunk_count"] == 580


def test_large_response_counts_without_retaining_or_hashing_a_partial_payload():
    summary = _StreamingTraceSummary()
    summary.update("a" * summary._MAX_DIGEST_BYTES)
    summary.update("é")
    assert not summary.payload
    assert summary.summary()["bytes"] == summary._MAX_DIGEST_BYTES + 2
    assert summary.summary()["sha256"] is None
