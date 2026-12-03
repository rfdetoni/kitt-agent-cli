"""Contract regression tests for public Responses API with ChatGPT plan access."""
import io
import json
from unittest.mock import patch

from kitt.llm.providers.base import LLMRequest
from kitt.llm.providers.openai_responses import OpenAIResponsesAdapter


def test_chatgpt_plan_catalog_filters_visibility_and_uses_slug():
    body = {"models": [
        {"slug": "available", "display_name": "Available", "visibility": "list"},
        {"slug": "hidden", "visibility": "hidden"},
        {"visibility": "list"},
    ]}
    with patch("kitt.llm.providers.openai_responses.secure_urlopen",
               return_value=io.BytesIO(json.dumps(body).encode())) as request:
        result = OpenAIResponsesAdapter().list_models(api_key="test")
    assert [(m.id, m.name) for m in result.models] == [("available", "Available")]
    assert request.call_args.args[0].full_url == "https://api.openai.com/v1/models"


def test_responses_stream_disables_storage_and_uses_bearer():
    body = (b'data: {"type":"response.output_text.delta","delta":"hello"}\n'
            b'data: {"type":"response.completed"}\n')
    with patch("kitt.llm.providers.openai_responses.secure_urlopen",
               return_value=io.BytesIO(body)) as request:
        assert list(OpenAIResponsesAdapter().stream(
            LLMRequest(model="test", messages=[{"role": "user", "content": "hello"}],
                       api_key="token")
        )) == ["hello"]
    sent = request.call_args.args[0]
    data = json.loads(sent.data)
    assert sent.full_url == "https://api.openai.com/v1/responses"
    assert sent.get_header("Authorization") == "Bearer token"
    assert data["store"] is False
    assert data["stream"] is True
    assert "temperature" not in data
