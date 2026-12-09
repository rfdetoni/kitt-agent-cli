"""Typed retry policy for transient provider failures."""
from __future__ import annotations

import math
import random
import time
import threading
from dataclasses import dataclass
from typing import Callable, Generator, Tuple, TypeVar

from kitt.llm.domain import (
    ProviderConnectionError,
    ProviderTransientTransportError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)

T = TypeVar("T")


_TERMINAL_PROVIDER_ERROR_CODES = (
    "agent_contract_invalid",
    "request_id_conflict",
    "conversation_state_conflict",
    "ui_automation_error",
    "content_filter",
    "safety_filter",
    "policy_violation",
)


@dataclass(frozen=True)
class RetryConfig:
    max_retries: int = 10
    base_delay_ms: int = 500
    max_delay_ms: int = 60000
    retryable_status: Tuple[int, ...] = (429, 500, 502, 503, 529)
    retry_timeouts: bool = True
    jitter_ratio: float = 0.25
    only_rate_limits: bool = False
    max_retry_after_seconds: float | None = None


class RetryPolicy:
    def __init__(self, config: RetryConfig | None = None):
        self.config = config or RetryConfig()

    def is_retryable(self, exc: Exception) -> bool:
        if self.config.only_rate_limits:
            if not isinstance(exc, ProviderRateLimitError):
                return False
            threshold = self.config.max_retry_after_seconds
            # A very long quota reset must be surfaced to the user instead
            # of occupying a worker for hours or replaying early.
            return (
                threshold is None or exc.retry_after is None
                or (math.isfinite(float(exc.retry_after)) and exc.retry_after <= threshold)
            )
        if isinstance(exc, ProviderRateLimitError):
            return True
        if isinstance(exc, ProviderTimeoutError):
            return self.config.retry_timeouts
        if isinstance(exc, ProviderTransientTransportError):
            return True
        if isinstance(exc, ProviderConnectionError):
            msg = str(exc).lower()
            if any(code in msg for code in _TERMINAL_PROVIDER_ERROR_CODES):
                return False
            if "violou o contrato de saída" in msg:
                return False
            status_strings = tuple(str(code) for code in self.config.retryable_status)
            keywords = (
                "rate limit",
                "quota",
                "too many requests",
                "overloaded",
                "temporarily unavailable",
                # These failures happen before an HTTP request is accepted by
                # the provider, so retrying cannot duplicate a WebChat turn.
                "connection refused",
                "network is unreachable",
                "host is unreachable",
                "no route to host",
                "temporary failure in name resolution",
                "name or service not known",
            )
            return any(s in msg for s in status_strings) or any(k in msg for k in keywords)
        return False

    def delay_seconds(self, exc: Exception, attempt: int) -> float:
        if isinstance(exc, ProviderRateLimitError) and exc.retry_after is not None:
            try:
                retry_after = float(exc.retry_after)
            except (TypeError, ValueError):
                retry_after = -1.0
            if math.isfinite(retry_after) and retry_after >= 0:
                return retry_after

        maximum = max(0.0, self.config.max_delay_ms / 1000.0)
        base = min(
            max(0.0, self.config.base_delay_ms / 1000.0) * (2 ** max(0, attempt)),
            maximum,
        )
        ratio = min(1.0, max(0.0, float(self.config.jitter_ratio)))
        low = max(0.0, base * (1.0 - ratio))
        high = min(maximum, base * (1.0 + ratio))
        if high <= low:
            return low
        return random.uniform(low, high)

    def execute_with_retry(
        self,
        fn: Callable[[], Generator[T, None, None]],
        *,
        on_attempt: Callable[[int], None] | None = None,
        wait_fn: Callable[[float], None] | None = None,
    ) -> Generator[T, None, None]:
        for attempt in range(self.config.max_retries + 1):
            # Callers use this hook to reserve one global-budget model call per
            # actual provider attempt. A rejected reservation must stop before
            # any network/provider side effect is started.
            if on_attempt is not None:
                on_attempt(attempt)
            emitted = False
            try:
                for item in fn():
                    emitted = True
                    yield item
                return
            except Exception as exc:
                # A request that already exposed output is not replay-safe:
                # repeating it can duplicate visible text or provider side effects.
                if emitted or attempt >= self.config.max_retries or not self.is_retryable(exc):
                    raise
                (wait_fn or time.sleep)(self.delay_seconds(exc, attempt))


class ProviderCooldowns:
    """Share provider-advised cooldowns across clients within a daemon process."""

    def __init__(self):
        self._lock = threading.Lock()
        self._until: dict[str, float] = {}

    def record(self, key: str, seconds: float) -> None:
        try:
            duration = float(seconds)
        except (TypeError, ValueError):
            return
        if not math.isfinite(duration) or duration <= 0:
            return
        # Do not retain an unbounded or malicious reset period.
        until = time.monotonic() + min(duration, 300.0)
        with self._lock:
            self._until[key] = max(until, self._until.get(key, 0.0))
            if len(self._until) > 256:
                now = time.monotonic()
                self._until = {k: v for k, v in self._until.items() if v > now}

    def wait(self, key: str, cancellation) -> None:
        while True:
            cancellation.check()
            with self._lock:
                remaining = self._until.get(key, 0.0) - time.monotonic()
            if remaining <= 0:
                return
            cancellation.wait(remaining)
