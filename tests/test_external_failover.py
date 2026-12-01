from unittest.mock import Mock
import pytest

from kitt.domain.entities import ModelProfile
from kitt.llm.client import LLMClient
from kitt.llm.domain import ProviderRateLimitError
from kitt.llm.failover import ProviderCircuitPool
from kitt.llm.retry import RetryConfig, RetryPolicy


def test_external_no_replay_even_with_custom_retry_policy():
    with LLMClient(ModelProfile(backend="chatgpt-plan", model="m"),
                   retry_policy=RetryPolicy(RetryConfig(max_retries=9))) as client:
        assert client.retry_policy.config.max_retries == 0


def test_external_no_cross_provider_replay():
    primary = ModelProfile(backend="chatgpt-plan", model="m")
    alternate = ModelProfile(backend="ollama", model="other")
    first, second = Mock(), Mock()
    first.chat_stream.side_effect = ProviderRateLimitError("quota")
    factory = lambda profile: first if profile is primary else second
    with ProviderCircuitPool().wrap(primary, [alternate], client_factory=factory) as client:
        with pytest.raises(ProviderRateLimitError):
            list(client.chat_stream([]))
    first.chat_stream.assert_called_once()
    second.chat_stream.assert_not_called()
