"""Tests for the opt-in Maven scenario and its redacted synthetic gate."""
from pathlib import Path
from urllib.request import Request

import pytest

from benchmarks import local_maven_lan_scenario as scenario


@pytest.mark.parametrize("url", [
    "http://192.168.1.4:8000/v1", "http://169.254.169.254:80/v1",
    "http://127.0.0.1:8000/v1?", "http://name:password@127.0.0.1:8000/v1",
    "http://localhost:8000/v1", "https://example.com:443/v1",
])
def test_benchmark_origin_rejects_untrusted_destinations(url):
    with pytest.raises(ValueError):
        scenario.endpoint(url)


def test_benchmark_allows_exact_opt_in_lan_only():
    assert scenario.endpoint("http://192.168.1.4:8000/v1", allow_lan=True).endswith(":8000/v1")
    with pytest.raises(ValueError):
        scenario.endpoint("http://169.254.169.254:80/v1", allow_lan=True)


def test_transport_rejects_credentials_and_unselected_model_before_io(monkeypatch):
    monkeypatch.setattr(scenario, "secure_urlopen", lambda *_a, **_k: pytest.fail("unexpected network"))
    endpoint = "http://127.0.0.1:8000/v1"
    wire = scenario._Wire(endpoint, "resident", False)
    for request in (
        Request(endpoint + "/models", headers={"Authorization": "Bearer fixture"}),
        Request(endpoint + "/chat/completions", b'{"model":"not-resident"}'),
        Request("http://127.0.0.1:9000/v1/models"),
    ):
        with pytest.raises(RuntimeError):
            wire(request)
    assert wire.denied == 3
    assert not wire.requests


def test_cache_report_never_reinterprets_invalid_counts_as_zero():
    row = dict(ttft_ms=None, invalid_sse_frames=0, prefill_tokens=None)
    scenario._observe_event({"usage": {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 120}}}, row, 0)
    assert row["cached_tokens"] == 120
    assert row["prefill_tokens"] is None


def test_mock_executes_the_real_turn_and_labels_simulated_evidence(tmp_path: Path):
    workspace = tmp_path / "bench"
    scenario.prepare(workspace)
    report = scenario.run(workspace, scenario.LOOPBACK, scenario.MODEL, simulated=True)
    assert report["passed"], report["gates"]
    assert report["model_rounds"] == 3
    assert report["gates"]["compound_not_evidence"]
    assert report["requests"][0]["estimated_input_tokens"] <= 3500
    assert report["requests"][1]["cached_tokens"] > 0
    assert report["host_verification"]["simulated"] is True
    assert report["server_measurements"] is False
    assert report["live_targets"] is None


def test_mock_final_text_cannot_make_failed_build_verified(tmp_path, monkeypatch):
    original = scenario._simulated_build

    def failed(argv, **options):
        from dataclasses import replace
        return replace(original(argv, **options), returncode=1, stdout="[ERROR] failed")

    monkeypatch.setattr(scenario, "_simulated_build", failed)
    workspace = tmp_path / "bench"
    scenario.prepare(workspace)
    result = scenario.run(workspace, scenario.LOOPBACK, scenario.MODEL, simulated=True)
    assert result["terminal"] == "TurnCompleted"  # Scripted model still says success.
    assert not result["passed"]
    assert not result["gates"]["model_build"]
    assert result["host_verification"] == {"passed": False}
