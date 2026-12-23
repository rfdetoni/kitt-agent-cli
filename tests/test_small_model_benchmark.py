import io
import json
import subprocess
import sys
import urllib.request

import pytest

from benchmarks import small_model_e2e as bench
from kitt.domain.entities import ModelProfile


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
        assert client.chat([{"role": "user", "content": "test"}]) == "reply"
        if "invoices.py" in fixture:
            fallback = bench.LLMClient(ModelProfile(backend="local", model="fallback"))
            with fallback, pytest.raises(RuntimeError, match="off-profile"):
                list(fallback.chat_stream([{"role": "user", "content": "test"}]))
        return dict(
            validation_ok=True, model_calls=1, duration_ms=1, measured_prompt_tokens=10,
            measured_completion_tokens=1, unchanged_tests=True, terminal_event="TurnCompleted",
            completion_validation_runs=2 if verify_before_final else 0, fixture_sha256="hash",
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
        return dict(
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
