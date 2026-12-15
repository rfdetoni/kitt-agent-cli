from __future__ import annotations

from kitt.domain.providers import ProviderConnectionError
from kitt.adapters.providers.retry import RetryConfig, RetryPolicy


def test_retry_policy_reports_every_real_provider_attempt():
    policy = RetryPolicy(
        RetryConfig(
            max_retries=2,
            base_delay_ms=0,
            max_delay_ms=0,
            jitter_ratio=0.0,
        )
    )
    attempts = []
    invocations = {"count": 0}

    def stream():
        invocations["count"] += 1
        if invocations["count"] == 1:
            raise ProviderConnectionError("503 temporarily unavailable")
        yield "ok"

    result = "".join(
        policy.execute_with_retry(stream, on_attempt=attempts.append)
    )

    assert result == "ok"
    assert invocations["count"] == 2
    assert attempts == [0, 1]


def test_shared_cooldown_applies_across_clients_and_honors_cancellation():
    from unittest.mock import patch
    from kitt.adapters.providers.retry import ProviderCooldowns
    from kitt.adapters.providers.http_security import TransportCancellation, TransportCancelled

    cooldown = ProviderCooldowns()
    clock = [100.0]

    class Cancellation:
        def check(self):
            pass

        def wait(self, seconds):
            clock[0] += seconds

    with patch("kitt.adapters.providers.retry.time.monotonic", side_effect=lambda: clock[0]):
        cooldown.record("same-endpoint-and-credential", 80)
        cooldown.wait("same-endpoint-and-credential", Cancellation())
        assert clock[0] == 180.0
        # A distinct provider credential is not held by another key's limit.
        before = clock[0]
        cooldown.wait("different-credential", Cancellation())
        assert clock[0] == before

        cooldown.record("cancelled", 20)
        cancellation = TransportCancellation()
        cancellation.cancel()
        try:
            cooldown.wait("cancelled", cancellation)
        except TransportCancelled:
            pass
        else:
            raise AssertionError("cancelled cooldown must abort")


def test_local_backend_retry_is_bounded_but_cloud_keeps_long_backoff():
    """A down loopback server must surface in seconds, not ~4 minutes.

    Regression: the cloud retry default (10 retries, delays up to 60 s)
    applied to local backends made every test that touched the semantic
    classifier without a running Ollama burn ~243 s of sleep, which is
    what pushed the CI critical-contracts job past its 20-minute timeout.
    """
    from kitt.adapters.providers.client import LLMClient
    from kitt.domain.entities import ModelProfile

    local = LLMClient(ModelProfile(backend="ollama", model="fixture"))
    try:
        config = local.retry_policy.config
        assert config.max_retries <= 2
        assert config.max_delay_ms <= 1000
        assert config.retry_timeouts is False
    finally:
        local.close()

    cloud = LLMClient(ModelProfile(
        backend="openai", model="fixture", base_url="https://api.example.invalid/v1",
    ))
    try:
        assert cloud.retry_policy.config.max_retries == 10
        assert cloud.retry_policy.config.max_delay_ms == 60000
    finally:
        cloud.close()


def test_semantic_filter_own_client_retry_is_bounded(monkeypatch):
    """The auxiliary classifier degrades to its deterministic fallback fast."""
    from kitt.context_filter import semantic_filter as semantic_module
    from kitt.domain.entities import ModelProfile

    captured = {}

    class FakeClient:
        def __init__(self, profile, retry_policy=None):
            captured["retry_policy"] = retry_policy

        def chat(self, messages, **kwargs):
            raise semantic_module.LLMError("connection refused")

    monkeypatch.setattr(semantic_module, "LLMClient", FakeClient)
    filter_ = semantic_module.SemanticFilter(
        context_profile=ModelProfile(backend="ollama", model="fixture"),
        llm_client=None,
    )
    result = filter_.filter_and_plan("Read hello.txt and report its content.")
    assert result.source == "FALLBACK"
    config = captured["retry_policy"].config
    assert config.max_retries <= 1
    assert config.max_delay_ms <= 1000
    assert config.retry_timeouts is False
