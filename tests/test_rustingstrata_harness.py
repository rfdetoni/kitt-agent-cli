"""Capture assertions are deterministic; live success requires the opt-in run."""
import io
import json
from urllib.request import Request

from benchmarks.rustingstrata_e2e import Capture, ENDPOINT, append_only_control, cache_extension_checks, common_prefix


def test_capture_records_wire_identity_usage_and_sse_without_reasoning():
    event = {"choices": [{"delta": {"reasoning_content": "PRIVATE_REASONING"}}]}
    tool = {"choices": [{"delta": {"tool_calls": [{"id": "call_live", "function": {"name": "kitt_runtime"}}]},
                          "finish_reason": "tool_calls"}]}
    usage = {"usage": {"prompt_tokens": 100, "completion_tokens": 5,
                       "prompt_tokens_details": {"cached_tokens": 80}},
             "timings": {"prompt_n": 7, "prompt_ms": 12, "predicted_ms": 20}}
    stream = (b": keepalive\n\n" + b"".join(b"data: " + json.dumps(item).encode() + b"\n\n"
                                           for item in (event, tool, usage)) + b"data: [DONE]\n\n")
    capture = Capture(lambda *args, **kwargs: io.BytesIO(stream))
    body = {"model": "qwen4", "messages": [{"role": "system", "content": "stable"},
            {"role": "assistant", "content": "visible", "reasoning_content": "PRIVATE_REQUEST_REASONING"}],
            "tools": [{"type": "function", "function": {"name": "kitt_runtime"}}],
            "api_key": "SYNTHETIC_PRIVATE_CREDENTIAL"}
    request = Request(ENDPOINT + "/chat/completions", data=json.dumps(body).encode())
    for _ in range(2):
        with capture(request) as response:
            list(response)
    row, second = capture.requests
    assert row["sse_done"] and row["keepalives"] == 1 and row["native_tool_deltas"] == 1
    assert row["finish_reason"] == "tool_calls"
    assert row["native_function_names"] == ["kitt_runtime"]
    assert row["usage"]["prompt_tokens_details"]["cached_tokens"] == 80
    assert row["usage"]["timings"]["prompt_n"] == 7
    assert row["request_bytes"] == second["exact_common_request_prefix_bytes"] == len(request.data)
    assert row["system_tools_sha256"] == second["system_tools_sha256"]
    assert "first_generated_delta_ms" in row and "ttft_visible_text_ms" not in row
    stored = json.dumps(capture.requests)
    assert "PRIVATE_REASONING" not in stored and "SYNTHETIC_PRIVATE_CREDENTIAL" not in stored
    assert "PRIVATE_REQUEST_REASONING" not in stored
    assert capture.last_body["messages"][1]["reasoning_content"] == "PRIVATE_REQUEST_REASONING"
    assert common_prefix(b"abc", b"abD") == 2


def test_append_only_control_preserves_actual_assistant_fields_without_persisting_reasoning():
    requests = []

    def transport(request, **kwargs):
        requests.append(json.loads(request.data))
        assert kwargs["local_only"] is True
        events = [
            {"choices": [{"delta": {"reasoning_content": "PRIVATE_CONTROL_REASONING"}}]},
            {"choices": [{"delta": {"content": "CACHE_CONTROL_READY"}, "finish_reason": "stop"}]},
            {"usage": {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 98}}},
        ]
        return io.BytesIO(b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events) + b"data: [DONE]\n\n")

    capture = Capture(transport)
    capture.last_body = {"model": "qwen4", "stream": True,
        "messages": [{"role": "system", "content": "stable"}],
        "tools": [{"type": "function", "function": {"name": "kitt_runtime"}}]}
    result = append_only_control(capture)
    assert result["passed"] and result["assistant_fields_preserved"]
    assert len(requests) == 3
    for before, after in zip(requests, requests[1:]):
        assert after["messages"][:len(before["messages"])] == before["messages"]
        assert after["messages"][-2] == {"role": "assistant", "content": "CACHE_CONTROL_READY",
                                       "reasoning_content": "PRIVATE_CONTROL_REASONING"}
    assert "PRIVATE_CONTROL_REASONING" not in json.dumps(capture.requests)


def test_cache_extension_rejects_early_divergence_and_missing_measurements():
    def row(prompt, cached):
        return {"usage": {"prompt_tokens": prompt, "prompt_tokens_details": {"cached_tokens": cached}}}

    # Same system prefix can survive an earlier conversation change while most
    # of the previous request no longer matches the server's cached prefix.
    assert cache_extension_checks([row(1000, 0), row(1200, 990)])[0]["passed"]
    assert not cache_extension_checks([row(1000, 0), row(1200, 100)])[0]["passed"]
    assert not cache_extension_checks([row(1000, 0), row(1200, None)])[0]["passed"]
    assert not cache_extension_checks([row(1000, 0), row(1200, 1201)])[0]["passed"]
    assert not cache_extension_checks([row(33, 0), row(50, 1)])[0]["passed"]
