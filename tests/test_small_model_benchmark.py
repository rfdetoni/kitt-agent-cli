import io
import json
import subprocess
import sys
import urllib.request

import pytest

from benchmarks import small_model_e2e as bench
from kitt.domain.entities import ModelProfile


def successful_effects(fixture):
    # Only report fixtures in transport-level tests; real source correctness
    # is independently exercised by the unittest-based fixture tests below.
    return {
        "unchanged_layout": True,
        "files": {name: text + "\n" for name, text in fixture.items()
                  if not name.startswith("test_")},
    }


@pytest.mark.parametrize("endpoint", [
    "http://10.0.0.42:8080/v1",
    "http://localhost:8080/v1",
    "http://user:password@127.0.0.1:8080/v1",
    "http://127.0.0.1:8080/v1?secret=true",
])
def test_benchmark_rejects_ambiguous_or_remote_endpoint(endpoint):
    with pytest.raises(ValueError, match="loopback"):
        bench.loopback_endpoint(endpoint)


def test_transport_refuses_wrong_model_origin_and_credentials_before_io(monkeypatch):
    def wire(request, **kwargs):
        pytest.fail("off-profile request reached the transport")

    monkeypatch.setattr(bench, "secure_urlopen", wire)
    endpoint = "http://127.0.0.1:8080/v1"
    gate = bench.SingleModelTransport(endpoint, "small-model")
    requests = [
        urllib.request.Request(f"{endpoint}/chat/completions", b'{"model":"fallback"}'),
        urllib.request.Request("http://127.0.0.1:8081/v1/chat/completions", b'{"model":"small-model"}'),
        urllib.request.Request(f"{endpoint}/models", headers={"Authorization": "Bearer test"}),
    ]
    for request in requests:
        with pytest.raises(RuntimeError, match="benchmark|Benchmark"):
            gate(request)
    assert gate.calls == 0
    assert gate.rejected == 3


def test_benchmark_reports_a_mixed_run_using_the_exact_model(tmp_path, monkeypatch, capsys):
    def wire(request, *, local_only, **kwargs):
        assert local_only is True
        if request.get_method() == "GET":
            return io.BytesIO(b'{"data":[{"id":"small-model"},{"id":"fallback"}]}')
        assert json.loads(request.data)["model"] == "small-model"
        result = {"choices": [{"delta": {"content": "reply"}, "finish_reason": "stop"}]}
        return io.BytesIO(b"data: " + json.dumps(result).encode() + b"\n\ndata: [DONE]\n\n")

    def trial(client, fixture, prompt, harness, *, verify_before_final):
        assert client.profile.supports_tools and client.profile.wire_format == "shell"
        assert client.retry_policy.config.max_retries == 0
        assert client.warm_session_cache() == {"warmed": False, "reason": bench.PREWARM_POLICY}
        assert client.chat([{"role": "user", "content": "test"}]) == "reply"
        if "invoices.py" in fixture:
            fallback = bench.LLMClient(ModelProfile(backend="local", model="fallback"))
            with fallback, pytest.raises(RuntimeError, match="off-profile"):
                list(fallback.chat_stream([{"role": "user", "content": "test"}]))
        assert verify_before_final
        return dict(
            **successful_effects(fixture),
            validation_ok=True, validation_strong_network_isolated=True,
            model_calls=1, duration_ms=1, measured_prompt_tokens=10,
            measured_completion_tokens=1, unchanged_tests=True, terminal_event="TurnCompleted",
            completion_validation_runs=2 if verify_before_final else 0, fixture_sha256="hash",
            trial_protocol_sha256="a"*64, terminal_error="password=VerySecret\nTool timeout",
            action_metrics={"read_valid": 1, "write_valid": 0},
            tool_observations=[{"operation": "process.run", "status":"timeout", "wall_ms":120000,"returncode":None}],
            wire_observations=[{"event":"ShellActionRejected", "payload":{
                "error_category":"invalid_action", "command":"sensitive command", "error":"sensitive output"}},
                {"event":"ContextCacheObserved","payload":{"prompt_tokens":10,"completion_tokens":1,
                "timings":{"predicted_ms":40,"sensitive":"do not report"}}}],
            initial_validation={"returncode": 1, "stdout":"private initial", "duration_ms": 1},
            validation={"returncode": 0, "stderr":"private final"},
        )

    monkeypatch.setattr(bench, "secure_urlopen", wire)
    monkeypatch.setattr(bench, "run_coding_trial", trial)
    output = tmp_path / "report.json"
    assert bench.main(["--live", "--model", "small-model", "--output", str(output)]) == 1
    report = json.loads(output.read_text())
    assert report == json.loads(capsys.readouterr().out)
    assert report["completion_rate"] == pytest.approx(2 / 3)
    assert report["wire_model_calls"] == 3
    assert [row["passed"] for row in report["scenarios"]] == [True, False, True]
    assert report["scenarios"][1]["blocked_off_profile_requests"] == 1
    assert report["scenarios"][2]["recovery_observed"] is True
    assert report["prewarm_policy"] == bench.PREWARM_POLICY
    assert report["request_timeout_s"] == 120
    first = report["scenarios"][0]
    assert first["model_timeline"][0]["status"] == "complete"
    assert first["source_effects"] == {"calc.py": "changed"}
    assert first["verify_before_final"] is True
    assert first["model_timeline"][0]["response"]["response_ordinal"] == 1
    assert "reply" not in output.read_text()
    assert first["model_timeline"][0]["gap_before_ms"] is None
    assert first["wire_http_requests"] == 2  # Includes local /props probe.
    assert first["terminal_error"].endswith("\nTool timeout") and "VerySecret" not in first["terminal_error"]
    assert first["action_metrics"]["read_valid"] == 1
    assert first["tool_observations"][0]["status"] == "timeout"
    assert first["wire_observations"][0] == {"event":"ShellActionRejected","error_category":"invalid_action"}
    assert first["wire_observations"][1]["native_timings"] == {"predicted_ms":40}
    assert first["initial_validation"] == {"returncode":1,"duration_ms":1}
    assert first["final_validation"] == {"returncode":0}
    assert first["trial_protocol_sha256"] != "a"*64 and len(first["trial_protocol_sha256"]) == 64
    assert "private initial" not in output.read_text() and "sensitive command" not in output.read_text()


@pytest.mark.parametrize(("name", "file", "corrected"), [
    ("edit", "calc.py", "def add(a, b):\n    return a + b\n"),
    ("implementation", "invoices.py", "def first_invoices(ids):\n    return list(dict.fromkeys(ids))\n"),
    ("validation", "shipping.py", "def fee(subtotal):\n    return 0 if subtotal >= 50 else 10\n"),
])
def test_fixtures_detect_failure_and_accept_known_correction(tmp_path, name, file, corrected):
    for relative, content in bench.SCENARIOS[name].fixture.items():
        (tmp_path / relative).write_text(content, encoding="utf-8")

    # The bundled fixture is trusted test code, never model-generated code.
    def run_unittest():
        return subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "discover", "-v"],
            cwd=tmp_path, capture_output=True, text=True, timeout=5, check=False,
        )

    initial = run_unittest()
    assert initial.returncode == 1 and "Ran 0 tests" not in initial.stderr
    (tmp_path / file).write_text(corrected, encoding="utf-8")
    verified = run_unittest()
    assert verified.returncode == 0 and "Ran 0 tests" not in verified.stderr


@pytest.mark.parametrize(("name", "file", "corrected"), [
    ("structural", "billing.py", "class Invoice:\n    def total(self, unit_price, quantity):\n        return unit_price * quantity\n\nclass Credit:\n    def total(self, unit_price, quantity):\n        return unit_price + quantity\n"),
    ("impact", "tax.py", "def tax_cents(amount_cents):\n    return amount_cents * 5 // 100\n"),
])
def test_extended_fixtures_detect_failure_and_accept_fix(tmp_path, name, file, corrected):
    for relative, content in bench.EXTENDED_SCENARIOS[name].fixture.items():
        (tmp_path / relative).write_text(content, encoding="utf-8")
    def run():
        return subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-v"],
                              cwd=tmp_path, capture_output=True, text=True, timeout=5, check=False)
    assert run().returncode == 1
    (tmp_path / file).write_text(corrected, encoding="utf-8")
    assert run().returncode == 0


def test_native_benchmark_uses_full_chat_shell_grammar_and_measured_usage(monkeypatch):
    from kitt.domain.providers import ShellResponse
    from kitt.domain.shell_facade import shell_grammar

    endpoint = "http://127.0.0.1:8080"
    props = {
        "provider": "kitt-inference", "api_version": 1, "loaded_model": "small-model",
        "server_id": "ef7c9b02-ba6a-4bb8-ad46-1c3746baa3a6",
        "boot_id": "f23cf621-b0d4-4023-8028-c898a533d47c",
        "context_window": 8192, "model_fingerprint": "model-fingerprint",
        "session_protocols": ["kitt-session/1"],
        "capabilities": ["sse", "full_chat", "grammar", "json_schema", "thinking"],
        "session_limits": {"max_output_tokens": 4096},
    }
    seen = []

    class Response(io.BytesIO):
        status = 200

        def __init__(self, raw, content_type="application/json"):
            super().__init__(raw)
            self.headers = {"Content-Type": content_type}

    def wire(request, *, local_only, **kwargs):
        assert local_only is True
        seen.append((request.get_method(), request.full_url))
        assert not request.has_header("Authorization")
        if request.full_url == f"{endpoint}/v1/models":
            return Response(b'{"data":[{"id":"small-model"},{"id":"fallback"}]}')
        if request.full_url == f"{endpoint}/props":
            return Response(json.dumps(props).encode())
        assert request.full_url == f"{endpoint}/v1/chat/completions"
        body = json.loads(request.data)
        assert body["model"] == "small-model"
        assert body["grammar"] == shell_grammar()
        assert body["stream_options"] == {"include_usage": True}
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        assert "thinking" not in body
        assert "messages" in body and body["messages"][-1]["content"] == "test"
        assert "tools" not in body and "response_format" not in body
        chunks = [
            {"choices": [{"delta": {"content": "pwd"}, "finish_reason": None}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 2},
             "timings": {"predicted_per_second": 42}},
        ]
        return Response(
            b"".join(b"data: " + json.dumps(chunk).encode() + b"\n\n" for chunk in chunks)
            + b"data: [DONE]\n\n", "text/event-stream",
        )

    def trial(client, fixture, prompt, harness, *, verify_before_final):
        assert client.profile.protocol == "kitt-inference"
        assert client.profile.supports_grammar and not client.profile.supports_tools
        usage = []
        chunks = list(client.chat_stream(
            [{"role": "user", "content": "test"}],
            tool_definitions=[{"name": "kitt_runtime", "description": "", "parameters": {}}],
            usage_callback=usage.append,
        ))
        assert len(chunks) == 1 and isinstance(chunks[0], ShellResponse)
        assert str(chunks[0]) == "pwd"
        assert len(usage) == 1 and usage[0]["finish_reason"] == "stop"
        assert usage[0]["timings"]["predicted_per_second"] == 42
        assert verify_before_final
        return dict(
            **successful_effects(fixture),
            validation_ok=True, model_calls=1, duration_ms=1,
            complete_measured_usage=True, validation_strong_network_isolated=True,
            measured_prompt_tokens=usage[0]["prompt_tokens"],
            measured_completion_tokens=usage[0]["completion_tokens"], unchanged_tests=True,
            terminal_event="TurnCompleted", completion_validation_runs=0, fixture_sha256="hash",
        )

    monkeypatch.setattr(bench, "secure_urlopen", wire)
    monkeypatch.setattr(bench, "run_coding_trial", trial)
    report = bench.run(f"{endpoint}/v1", "small-model", 8192, "edit", provider="kitt-inference")
    assert report["passed"] and report["wire_model_calls"] == 1
    assert report["wire_http_requests"] == len(seen)
    assert seen == [
        ("GET", f"{endpoint}/v1/models"), ("GET", f"{endpoint}/props"),
        ("GET", f"{endpoint}/props"), ("POST", f"{endpoint}/v1/chat/completions"),
    ]
    assert report["scenarios"][0]["measured_prompt_tokens"] == 20
    assert report["scenarios"][0]["measured_completion_tokens"] == 2
    details = report["scenarios"][0]["model_timeline"][0]["response"]
    assert details["adapter_type"] == "shell"
    assert details["literal_preview"] == "pwd"
    assert details["finish_reason"] == "stop"


@pytest.mark.parametrize("field,value", [
    ("loaded_model", "fallback"), ("provider", "unrelated"),
    ("capabilities", ["full_chat", "json_schema"]),
])
def test_native_benchmark_refuses_unqualified_props_before_model_call(monkeypatch, field, value):
    props = {
        "provider": "kitt-inference", "loaded_model": "small-model",
        "capabilities": ["full_chat", "grammar", "json_schema"],
    }
    props[field] = value

    def wire(request, **kwargs):
        assert request.get_method() == "GET"
        if request.full_url.endswith("/models"):
            return io.BytesIO(b'{"data":[{"id":"small-model"}]}')
        assert request.full_url.endswith("/props")
        return io.BytesIO(json.dumps(props).encode())

    monkeypatch.setattr(bench, "secure_urlopen", wire)
    with pytest.raises(ValueError, match="exact loaded model|full-chat grammar"):
        bench.run("http://127.0.0.1:8080/v1", "small-model", 8192, "edit", provider="kitt-inference")


def test_benchmark_preserves_setup_failure_in_json(monkeypatch, tmp_path, capsys):
    def fail(*args, **kwargs):
        raise RuntimeError("token=VerySecret\nmissing capability")

    monkeypatch.setattr(bench, "run", fail)
    output = tmp_path / "failed.json"
    assert bench.main(["--live", "--model", "small-model", "--output", str(output)]) == 2
    report = json.loads(output.read_text())
    assert report["status"] == "unavailable" and not report["passed"]
    assert "VerySecret" not in report["error"] and report["error"].endswith("\nmissing capability")
    assert "VerySecret" not in capsys.readouterr().err


def test_transport_counts_only_exact_local_metadata_and_model_requests(monkeypatch):
    def wire(request, *, local_only, **kwargs):
        assert local_only is True
        return io.BytesIO(b"{}")

    monkeypatch.setattr(bench, "secure_urlopen", wire)
    endpoint = "http://127.0.0.1:8080"
    gate = bench.SingleModelTransport(endpoint+"/v1", "small-model")
    gate(urllib.request.Request(endpoint+"/props"), local_only=False)
    gate(urllib.request.Request(endpoint+"/tokenize", b'{"content":"test","add_special":false}'))
    gate(urllib.request.Request(endpoint+"/v1/chat/completions", b'{"model":"small-model"}'))
    assert gate.calls == 1 and gate.http_requests == 3
    with pytest.raises(RuntimeError, match="off-profile"):
        gate(urllib.request.Request(endpoint+"/tokenize", b'{"content":"test","add_special":false,"model":"fallback"}'))
    assert gate.calls == 1 and gate.http_requests == 3 and gate.rejected == 1


def test_model_timeline_reports_host_gap_between_completed_calls(monkeypatch):
    import time

    def wire(request, **kwargs):
        if request.get_method() == "GET":
            return io.BytesIO(b'{"data":[{"id":"small-model"}]}')
        obj = {"choices":[{"delta":{"content":"reply"},"finish_reason":"stop"}]}
        return io.BytesIO(b"data: " + json.dumps(obj).encode() + b"\n\ndata: [DONE]\n\n")

    def trial(client, fixture, prompt, harness, *, verify_before_final):
        assert client.chat([{"role":"user","content":"test"}]) == "reply"
        time.sleep(0.03)  # Host work between provider invocations.
        assert client.chat([{"role":"user","content":"test"}]) == "reply"
        return dict(**successful_effects(fixture),
                    validation_ok=True, validation_strong_network_isolated=True,
                    model_calls=2, duration_ms=45, measured_prompt_tokens=10,
                    measured_completion_tokens=2, unchanged_tests=True,
                    terminal_event="TurnCompleted", completion_validation_runs=0, fixture_sha256="hash")

    monkeypatch.setattr(bench, "secure_urlopen", wire)
    monkeypatch.setattr(bench, "run_coding_trial", trial)
    report = bench.run("http://127.0.0.1:8080/v1", "small-model", 8192, "edit")
    timeline = report["scenarios"][0]["model_timeline"]
    assert len(timeline) == 2
    assert timeline[0]["gap_before_ms"] is None
    assert timeline[1]["gap_before_ms"] >= 25
    assert all(item["status"] == "complete" for item in timeline)
    assert timeline[1]["start_ms"] > timeline[0]["start_ms"]
    assert [item["response"]["response_ordinal"] for item in timeline] == [1, 1]


@pytest.mark.parametrize("content", [
    "cat", "cat calc.py", "script", "ls -la",
])
def test_response_summary_previews_only_safe_fixture_literals(content):
    raw = json.dumps({"type": "shell", "content": content})
    details = bench.response_summary(raw, bench.SCENARIOS["edit"].fixture, "shell")
    assert details["envelope"] == "shell"
    assert details["literal_preview"] == content


@pytest.mark.parametrize("raw", [
    json.dumps({"type": "shell", "content": "cat /home/private/source.py"}),
    json.dumps({"type": "shell", "content": "echo secret=VerySecret"}),
    json.dumps({"type": "final", "content": "a raw private value"}),
    "arbitrary malformed private text",
])
def test_response_summary_does_not_store_arbitrary_model_text(raw):
    details = bench.response_summary(raw, bench.SCENARIOS["edit"].fixture, "shell")
    assert "literal_preview" not in details
    for value in ("private", "VerySecret", "arbitrary"):
        assert value not in json.dumps(details)


@pytest.mark.parametrize("files,layout", [
    ({"calc.py": bench.SCENARIOS["edit"].fixture["calc.py"]}, True),
    ({"calc.py": "modified"}, False),
    ({}, True),
])
def test_benchmark_cannot_pass_without_verified_source_effect(monkeypatch, files, layout):
    def wire(request, **kwargs):
        if request.get_method() == "GET":
            return io.BytesIO(b'{"data":[{"id":"small-model"}]}')
        result = {"choices": [{"delta":{"content":"reply"}, "finish_reason":"stop"}]}
        return io.BytesIO(b"data: " + json.dumps(result).encode() + b"\n\ndata: [DONE]\n\n")

    def trial(client, fixture, prompt, harness, *, verify_before_final):
        assert client.chat([{"role":"user","content":"test"}]) == "reply"
        return dict(validation_ok=True, validation_strong_network_isolated=True,
                    model_calls=1, duration_ms=5, measured_prompt_tokens=10,
                    measured_completion_tokens=2, unchanged_tests=True,
                    terminal_event="TurnCompleted", completion_validation_runs=1,
                    fixture_sha256="hash", files=files, unchanged_layout=layout)

    monkeypatch.setattr(bench, "secure_urlopen", wire)
    monkeypatch.setattr(bench, "run_coding_trial", trial)
    report = bench.run("http://127.0.0.1:8080/v1", "small-model", 8192, "edit")
    assert not report["passed"]
    assert not report["scenarios"][0]["passed"]


def test_response_summary_keeps_typed_final_opaque():
    raw = json.dumps({"type": "shell", "content": "cat calc.py"})
    details = bench.response_summary(raw, bench.SCENARIOS["edit"].fixture, "final")
    assert details == {"adapter_type": "final", "envelope": "not_applicable",
                       "content_chars": len(raw)}
