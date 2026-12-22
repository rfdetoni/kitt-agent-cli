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


def _usage(total, cached):
    return {"prompt_tokens": total, "prompt_tokens_details": {"cached_tokens": cached}}


@pytest.mark.parametrize(("frames", "expected"), [
    ([{"timings": {"prompt_n": 600, "cache_n": 400}}], (1000, 400, 600, "timings")),
    ([{"timings": {"prompt_n": 100, "cache_n": 900}}], (1000, 900, 100, "timings")),
    ([{"timings": {"prompt_n": 100, "cache_n": 0}}], (100, 0, 100, "timings")),
    ([{"timings": {"prompt_n": 100, "cache_n": True}}], (None, None, None, None)),
    ([{"timings": {"cache_n": 400}}], (None, None, None, None)),
    ([{"usage": _usage(100, 120), "timings": {"prompt_n": 600, "cache_n": 400}}],
     (100, None, None, "usage")),
    ([{"usage": {"prompt_tokens": 900}, "timings": {"prompt_n": 600, "cache_n": 400}}],
     (900, None, None, None)),
    ([{"timings": {"prompt_n": 100, "cache_n": 900}}, {"usage": _usage(900, 200)},
      {"timings": {"prompt_n": 100, "cache_n": 900}}], (900, 200, 700, "usage")),
    ([{"usage": _usage(1000, 400), "timings": {"prompt_n": 900, "cache_n": 900}}],
     (1000, 400, 600, "usage")),
])
def test_cache_counter_semantics(frames, expected):
    keys = ("prompt_tokens", "cached_tokens", "prefill_tokens", "prompt_count_source")
    row = dict.fromkeys(keys)
    row.update(ttft_ms=None, invalid_sse_frames=0)
    for frame in frames:
        scenario._observe_event(frame, row, 0)
    assert tuple(row[key] for key in keys) == expected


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
