import io
import json
from unittest.mock import patch
import pytest
from kitt.llm.domain import ProviderRecoverableError, ProviderProtocolError
from kitt.llm.providers.base import LLMRequest
from kitt.llm.providers.openai_responses import OpenAIResponsesAdapter

TOOLS = [{"name":"read_file", "args":{"path":"string"}}]
ITEM = {"type":"function_call","id":"fc_1","call_id":"call_1",
        "name":"read_file","arguments":'{"path":"README.md"}'}

def sse(*events):
    return io.BytesIO(b"".join(b"data: "+json.dumps(e).encode()+b"\n\n" for e in events))

def request(messages=None):
    return LLMRequest(model="test", api_key="synthetic", messages=messages or [],
                      tool_definitions=TOOLS)

def test_native_call_and_receipt():
    adapter = OpenAIResponsesAdapter(chatgpt_plan=True)
    with patch("kitt.llm.providers.openai_responses.secure_urlopen",return_value=sse(
        {"type":"response.output_text.delta","delta":"I'll read it."},
        {"type":"response.output_item.added","item":{**ITEM,"arguments":""}},
        {"type":"response.function_call_arguments.delta","delta":ITEM["arguments"]},
        {"type":"response.output_item.done","item":ITEM},
        {"type":"response.completed","response":{"status":"completed","output":[ITEM]}}
    )) as network:
        call = list(adapter.stream(request()))[0]
    assert call.startswith("<kitt-tool>")
    body = json.loads(network.call_args.args[0].data)
    assert body["tools"][0]["name"] == "read_file"
    assert body["tools"][0]["strict"] is False
    assert body["parallel_tool_calls"] is False
    assert "max_output_tokens" not in body
    messages = [{"role":"assistant","content":call},
                {"role":"user","content":"Result from the host: README content"}]
    with patch("kitt.llm.providers.openai_responses.secure_urlopen",return_value=sse(
        {"type":"response.output_text.delta","delta":"Read successfully."},
        {"type":"response.completed"}
    )) as network:
        assert list(adapter.stream(request(messages))) == ["Read successfully."]
    items = json.loads(network.call_args.args[0].data)["input"]
    assert items[0]["type"] == "function_call" and items[0]["call_id"] == "call_1"
    assert items[1]["type"] == "function_call_output" and items[1]["call_id"] == "call_1"
    assert items[1]["output"] == "Result from the host: README content"

@pytest.mark.parametrize("events", [
    [{"type":"response.output_item.done","item":{**ITEM,"name":"write_file"}},
     {"type":"response.completed"}],
    [{"type":"response.output_item.done","item":ITEM},
     {"type":"response.output_item.done","item":{**ITEM,"call_id":"call_2"}},
     {"type":"response.completed"}],
    [{"type":"response.output_text.delta","delta":"to=kitt_runtime (json) {}"},
     {"type":"response.completed"}],
])
def test_invalid_calls_never_yield_actions(events):
    with patch("kitt.llm.providers.openai_responses.secure_urlopen",return_value=sse(*events)):
        with pytest.raises(ProviderRecoverableError):
            list(OpenAIResponsesAdapter(chatgpt_plan=True).stream(request()))

def test_incomplete_call_never_dispatches():
    with patch("kitt.llm.providers.openai_responses.secure_urlopen",return_value=sse(
        {"type":"response.output_item.done","item":ITEM}
    )):
        with pytest.raises(ProviderProtocolError):
            list(OpenAIResponsesAdapter(chatgpt_plan=True).stream(request()))
