from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass
from typing import Callable

from kitt.adapters.providers.client import LLMClient
from kitt.adapters.providers.endpoint_security import normalize_endpoint_origin
from kitt.domain.providers import ProviderRecoverableError
from kitt.adapters.providers.retry import RetryPolicy


@dataclass
class _ProviderState:
    failures: int = 0
    parked_until: float = 0.0
    last_error: str = ""


def _identity(profile) -> tuple[str, str, str]:
    backend = str(getattr(profile, "backend", "") or "").strip().lower()
    raw_url = str(getattr(profile, "base_url", "") or "").strip()
    if backend == "kitt-inference" and raw_url:
        try:
            normalized_url = normalize_endpoint_origin(raw_url)
        except ValueError:
            normalized_url = raw_url.rstrip("/").lower()
    else:
        normalized_url = raw_url.rstrip("/").lower()
    return (
        backend,
        normalized_url,
        str(getattr(profile, "model", "") or "").strip(),
    )


class ProviderCircuitPool:
    """Bounded provider parking and fallback over existing model profiles."""

    def __init__(self, park_seconds: float = 30.0, clock: Callable[[], float] = time.monotonic):
        self.park_seconds = max(1.0, float(park_seconds))
        self._clock = clock
        self._states: dict[tuple[str, str, str], _ProviderState] = {}
        self._lock = threading.RLock()
        self._retry = RetryPolicy()

    def is_open(self, profile) -> bool:
        now = self._clock()
        with self._lock:
            state = self._states.get(_identity(profile))
            return bool(state and state.parked_until > now)

    def state(self, profile):
        with self._lock:
            value = self._states.get(_identity(profile), _ProviderState())
            return {
                "failures": value.failures,
                "parked_until": value.parked_until,
                "last_error": value.last_error,
            }

    def mark_success(self, profile):
        with self._lock:
            self._states[_identity(profile)] = _ProviderState()

    def mark_failure(self, profile, exc: Exception):
        key = _identity(profile)
        with self._lock:
            state = self._states.setdefault(key, _ProviderState())
            state.failures += 1
            multiplier = min(8, 2 ** max(0, state.failures - 1))
            state.parked_until = self._clock() + self.park_seconds * multiplier
            state.last_error = f"{type(exc).__name__}: {exc}"

    def retryable(self, exc: Exception) -> bool:
        # The proxy explicitly confirmed that an empty model action did not
        # execute a host tool. An already configured, trusted *other* profile
        # can be tried safely, but never replay partial output or one profile.
        if isinstance(exc, ProviderRecoverableError):
            return exc.code == "agent_contract_empty_action"
        return self._retry.is_retryable(exc)

    def candidates(self, primary, alternatives):
        unique = []
        seen = set()
        for profile in [primary, *list(alternatives or [])]:
            key = _identity(profile)
            if key in seen:
                continue
            seen.add(key)
            unique.append(profile)

        now = self._clock()
        with self._lock:
            ready = [
                profile
                for profile in unique
                if self._states.get(_identity(profile), _ProviderState()).parked_until <= now
            ]
            if ready:
                return ready
            return sorted(
                unique,
                key=lambda profile: self._states.get(
                    _identity(profile), _ProviderState()
                ).parked_until,
            )[:1]

    def wrap(self, primary, alternatives=(), client_factory=LLMClient):
        return FailoverLLMClient(
            self,
            primary,
            alternatives,
            client_factory=client_factory,
        )


class FailoverLLMClient:
    """LLMClient-compatible wrapper that never replays partial visible output."""

    def __init__(self, pool, primary, alternatives=(), *, client_factory=LLMClient):
        self.pool = pool
        self.profile = primary
        self.alternatives = list(alternatives or [])
        self.client_factory = client_factory
        self._clients = {}
        self.last_response_profile = None

    def _client(self, profile):
        key = _identity(profile)
        client = self._clients.get(key)
        if client is None:
            client = self.client_factory(profile)
            self._clients[key] = client
        return client

    def _candidates(self):
        primary_backend = str(getattr(self.profile, "backend", "") or "").strip().lower()
        primary_protocol = str(getattr(self.profile, "protocol", "") or "").strip().lower()
        if (primary_backend in {"kitt-inference", "neuralsplice"} or primary_protocol in {"kitt-inference", "neuralsplice"}
                or getattr(self.profile, "trust_local_network", False) is True):
            # Explicit local processing must not silently send the same prompt to another origin.
            return [self.profile]
        # Configured profiles are not endpoint authorization. An untrusted
        # fallback must not mask the selected provider's connection error.
        alternatives = []
        for profile in self.alternatives:
            policy = getattr(self._client(profile), "endpoint_policy", None)
            if policy is None or policy.is_trusted(profile.backend, profile.base_url):
                alternatives.append(profile)
        return self.pool.candidates(self.profile, alternatives)

    @property
    def capabilities(self):
        return getattr(self._client(self.profile), "capabilities", None)

    def create_kitt_proxy_browser_gateway(
        self, session_key=None, *, origin_scope=()
    ):
        """Expose the selected client's host-validated browser capability.

        Fallback providers must not supply authority for the primary session.
        """
        factory = getattr(
            self._client(self.profile), "create_kitt_proxy_browser_gateway", None
        )
        if factory is None:
            return None
        return factory(session_key, origin_scope=origin_scope)

    def hold_conversation_cache(self, session_key=None):
        factory = getattr(
            self._client(self.profile), "hold_conversation_cache", None)
        return bool(factory(session_key)) if factory is not None else False

    def release_conversation_cache(self, session_key=None):
        factory = getattr(
            self._client(self.profile), "release_conversation_cache", None)
        return bool(factory(session_key)) if factory is not None else False

    def warm_session_cache(self, session_key=None, **kwargs):
        factory = getattr(
            self._client(self.profile), "warm_session_cache", None)
        if factory is None:
            return {"warmed": False, "reason": "unsupported"}
        return factory(session_key, **kwargs)

    def chat(self, *args, **kwargs):
        last = None
        for profile in self._candidates():
            try:
                result = self._client(profile).chat(*args, **kwargs)
                self.pool.mark_success(profile)
                return result
            except Exception as exc:
                last = exc
                if not self.pool.retryable(exc):
                    raise
                self.pool.mark_failure(profile, exc)
        if last is not None:
            raise last
        raise RuntimeError("no provider candidates available")

    def chat_stream(self, *args, **kwargs):
        self.last_response_profile = None
        last = None
        for profile in self._candidates():
            emitted = False
            try:
                for chunk in self._client(profile).chat_stream(*args, **kwargs):
                    emitted = True
                    yield chunk
                self.last_response_profile = profile
                self.pool.mark_success(profile)
                return
            except Exception as exc:
                last = exc
                if emitted or not self.pool.retryable(exc):
                    raise
                self.pool.mark_failure(profile, exc)
        if last is not None:
            raise last

    async def achat_stream(self, *args, **kwargs):
        self.last_response_profile = None
        last = None
        for profile in self._candidates():
            emitted = False
            try:
                client = self._client(profile)
                if hasattr(client, "achat_stream"):
                    async for chunk in client.achat_stream(*args, **kwargs):
                        emitted = True
                        yield chunk
                else:
                    chunks = await asyncio.to_thread(
                        lambda: list(client.chat_stream(*args, **kwargs))
                    )
                    for chunk in chunks:
                        emitted = True
                        yield chunk
                self.last_response_profile = profile
                self.pool.mark_success(profile)
                return
            except Exception as exc:
                last = exc
                if emitted or not self.pool.retryable(exc):
                    raise
                self.pool.mark_failure(profile, exc)
        if last is not None:
            raise last

    def close(self):
        for client in self._clients.values():
            close = getattr(client, "close", None)
            if close is not None:
                close()
        self._clients.clear()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
