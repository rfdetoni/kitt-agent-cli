import errno
import io
import json
import ssl
from unittest.mock import patch

import pytest

from kitt.llm.domain import ProviderConnectionError, ProviderTransientTransportError
from kitt.llm.providers.base import LLMRequest
from kitt.llm.providers.openai_responses import OpenAIResponsesAdapter
from kitt.llm.retry import RetryConfig, RetryPolicy


class Aborted(io.BytesIO):
    def __iter__(self):
        yield from super().__iter__()
        raise ConnectionAbortedError(errno.ECONNABORTED, "synthetic abort")


def event(kind, **kw):
    return ("data: " + json.dumps({"type": kind, **kw}) + "\n\n").encode()


def request():
    return LLMRequest(model="test", api_key="synthetic", messages=[
        {"role":"assistant","content":'<kitt-tool>{"id":"call_1","name":"read_file","arguments":{"path":"index.html"}}</kitt-tool>'},
        {"role":"user","content":"Result from the host: file not found"}],
        tool_definitions=[{"name":"read_file","args":{"path":"string"}}])


def test_retry_interrupted_round_preserves_host_receipt():
    adapter = OpenAIResponsesAdapter(chatgpt_plan=True)
    partial = Aborted(event("response.output_text.delta", delta="partial"))
    completed = io.BytesIO(event("response.output_text.delta", delta="ok") +
                           event("response.completed"))
    policy = RetryPolicy(RetryConfig(max_retries=2, base_delay_ms=0))
    req = request()
    with patch("kitt.llm.providers.openai_responses.secure_urlopen",
               side_effect=[partial, completed]) as transport:
        result = list(policy.execute_with_retry(lambda: adapter.stream(req), wait_fn=lambda _: None))
    assert result == ["ok"]
    assert transport.call_count == 2
    payloads = [json.loads(call.args[0].data) for call in transport.call_args_list]
    assert payloads[0] == payloads[1]
    assert payloads[0]["input"][-1]["type"] == "function_call_output"


def test_abort_after_completion_is_not_failure():
    adapter = OpenAIResponsesAdapter(chatgpt_plan=True)
    response = Aborted(event("response.output_text.delta", delta="done") + event("response.completed"))
    with patch("kitt.llm.providers.openai_responses.secure_urlopen", return_value=response):
        assert list(adapter.stream(request())) == ["done"]


def test_tls_error_is_not_retryable():
    with patch("kitt.llm.providers.openai_responses.secure_urlopen",
               side_effect=ssl.SSLCertVerificationError("synthetic certificate failure")):
        with pytest.raises(ProviderConnectionError) as exc:
            list(OpenAIResponsesAdapter(chatgpt_plan=True).stream(request()))
    assert not isinstance(exc.value, ProviderTransientTransportError)
    assert not RetryPolicy().is_retryable(exc.value)


def test_retry_exhaustion_is_typed():
    policy = RetryPolicy(RetryConfig(max_retries=2, base_delay_ms=0))
    with patch("kitt.llm.providers.openai_responses.secure_urlopen",
               side_effect=ConnectionAbortedError(errno.ECONNABORTED, "synthetic")) as transport:
        with pytest.raises(ProviderTransientTransportError):
            list(policy.execute_with_retry(lambda: OpenAIResponsesAdapter(chatgpt_plan=True).stream(request()),
                                           wait_fn=lambda _: None))
    assert transport.call_count == 3
