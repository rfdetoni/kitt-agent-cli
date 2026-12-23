"""Native Python HTTP client for supported LLM providers."""
from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from kitt.adapters.providers.http_security import TransportCancellation, cancellation_scope, secure_urlopen
from kitt.adapters.providers.privacy import profile_processing_is_local

from typing import Callable, Dict, Generator, List, Optional

from kitt.domain.entities import ModelProfile
from kitt.domain.local_model import is_trusted_lan_profile
from kitt.adapters.observability.logging import TRACE_LEVEL, summarize_trace_messages, summarize_trace_text, trace_event
from kitt_protocol import (
    AGENT_CONTRACT_HEADER,
    AGENT_CONTRACT_VERSION,
    AGENT_ROUTE_HEADER,
)
from kitt.adapters.providers.agent_contract import normalize_agent_route
from kitt.adapters.providers.auth import ProviderAuthService
from kitt.adapters.providers.browser_gateway import KittProxyBrowserGateway
from kitt.adapters.providers.endpoint_security import (
    ProviderEndpointTrustStore,
    resolve_endpoint_credential,
)
from kitt.domain.providers import (
    ProviderAuthError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderError,
    ProviderProtocolError,
    ProviderTimeoutError,
)
from kitt.adapters.providers.kitt_proxy_capabilities import (
    KittProxyCapabilities,
    discover_kitt_proxy_capabilities,
)
from kitt.domain.providers import LLMRequest
from kitt.adapters.providers.backends.kitt_reverse_proxy import KittReverseProxyAdapter
from kitt.adapters.providers.registry import ProviderRegistry
from kitt.adapters.providers.retry import RetryConfig, RetryPolicy, ProviderCooldowns
from kitt.prompts import normalize_execution_system_prompt
from kitt.domain.routing import ModelCapabilities


logger = logging.getLogger(__name__)

_FREE_LLM_API_COOLDOWNS = ProviderCooldowns()

# On-demand num_ctx stabilization: changing num_ctx between rounds of one
# turn can make Ollama reload the model / drop KV reuse, so within a
# turn the sent value only grows (clients are rebuilt per turn, hence
# process-global, bounded). A new turn may shrink again: one possible
# reload at turn start in exchange for reclaiming VRAM on small turns.
_NUM_CTX_LOCK = threading.Lock()
_NUM_CTX_BY_TURN: Dict[str, int] = {}
_MAX_NUM_CTX_TURNS = 64


def _stabilize_num_ctx(key: Optional[str], value: int) -> int:
    if not key or value <= 0:
        return value
    with _NUM_CTX_LOCK:
        previous = _NUM_CTX_BY_TURN.get(key, 0)
        stabilized = max(previous, value)
        if key not in _NUM_CTX_BY_TURN and len(_NUM_CTX_BY_TURN) >= _MAX_NUM_CTX_TURNS:
            _NUM_CTX_BY_TURN.pop(next(iter(_NUM_CTX_BY_TURN)))
        _NUM_CTX_BY_TURN[key] = stabilized
        return stabilized


def clear_num_ctx_stabilization() -> None:
    """Test/operator reset for the per-turn num_ctx registry."""
    with _NUM_CTX_LOCK:
        _NUM_CTX_BY_TURN.clear()


# F6 economic warm: clients are rebuilt per turn, so "already warmed"
# state is process-global and bounded, like the slot registry. A session
# warms at most once per residency window; a model warmed recently by
# any session is probably still resident, which lowers the miss
# probability the economics decision uses (see domain.local_model).
_WARM_LOCK = threading.Lock()
_WARMED_SESSIONS: Dict[str, float] = {}
_WARMED_MODELS: Dict[str, float] = {}
_MAX_WARMED = 64
_WARM_RESIDENCY_SECONDS = 25 * 60.0


def clear_warm_registry() -> None:
    """Test/operator reset for the session-warm registry."""
    with _WARM_LOCK:
        _WARMED_SESSIONS.clear()
        _WARMED_MODELS.clear()


# RustingStrata preserve-thinking: the server keeps earlier <think>
# blocks in the rendered prefix (its template would drop them and
# force a full prefill), but KITT history deliberately strips reasoning
# before persistence. Bridge the two with a bounded, process-local,
# never-persisted cache: think blocks captured from this session's own
# streamed replies are reinserted on the wire only, keyed by session
# scope + hash of the stripped assistant text they preceded. Nothing
# here reaches the user, memory, ledger or disk; a restart simply
# loses the cache and pays one full prefill.
_THINK_LOCK = threading.Lock()
_THINK_CACHE: Dict[str, str] = {}
_MAX_THINK_ENTRIES = 64
_MAX_THINK_CHARS = 65_536
_THINK_BLOCK_RE = None


def clear_think_cache() -> None:
    """Test/operator reset for the in-memory think-block cache."""
    with _THINK_LOCK:
        _THINK_CACHE.clear()


def _think_cache_key(scope: str, stripped_text: str) -> str:
    return hashlib.sha256(
        (scope + "\0" + stripped_text).encode("utf-8")).hexdigest()


def _remember_think_blocks(scope: str, full_text: str) -> None:
    global _THINK_BLOCK_RE
    if not scope or "<think>" not in full_text:
        return
    import re as _re

    if _THINK_BLOCK_RE is None:
        _THINK_BLOCK_RE = _re.compile(r"<think>.*?</think>", _re.DOTALL)
    blocks = _THINK_BLOCK_RE.findall(full_text)
    if not blocks:
        return
    from kitt.domain.local_model import strip_thinking

    stripped = strip_thinking(full_text)
    if not stripped:
        return
    block = "".join(blocks)[:_MAX_THINK_CHARS]
    with _THINK_LOCK:
        key = _think_cache_key(scope, stripped)
        if key not in _THINK_CACHE and len(_THINK_CACHE) >= _MAX_THINK_ENTRIES:
            _THINK_CACHE.pop(next(iter(_THINK_CACHE)))
        _THINK_CACHE[key] = block


def _recall_think_blocks(scope: str, stripped_text: str) -> Optional[str]:
    if not scope or not stripped_text:
        return None
    with _THINK_LOCK:
        return _THINK_CACHE.get(_think_cache_key(scope, stripped_text))


def _wait_for_local_kitt_proxy(
    base_url: str,
    cancellation: TransportCancellation,
    *,
    timeout_seconds: float = 30.0,
) -> bool:
    """Wait only for a local proxy that has not started listening yet.

    The probe is a GET to /healthz; no chat POST is ever replayed here. A
    reachable, older proxy without /healthz is left to normal negotiation.
    """
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        return False
    health_url = f"{parsed.scheme}://{parsed.netloc}/healthz"
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while True:
        cancellation.check()
        request = urllib.request.Request(
            health_url, headers={"User-Agent": "Kitt-Agent-CLI/readiness"}, method="GET"
        )
        try:
            with secure_urlopen(request, timeout=1.0) as response:
                return response.status == 200
        except urllib.error.HTTPError as exc:
            # The HTTP listener exists. Let normal capability/error handling
            # decide whether this is a compatible proxy.
            if exc.code not in (502, 503):
                return True
        except urllib.error.URLError as exc:
            if not isinstance(exc.reason, ConnectionRefusedError):
                return False
        except ConnectionRefusedError:
            pass

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProviderConnectionError(
                f"KITT reverse proxy at {parsed.netloc} did not become ready "
                "within the startup window; start/check the managed proxy and retry."
            )
        cancellation.wait(min(1.0, remaining))

_SHARED_LLM_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="kitt-llm",
)


class _StreamingTraceSummary:
    _MAX_DIGEST_BYTES = 1024 * 1024

    def __init__(self) -> None:
        self.payload = bytearray()
        self.chars = 0
        self.bytes = 0
        self.chunks = 0
        self.started = time.monotonic()
        self.first: float | None = None
        self.last: float | None = None
        self.usage: Dict[str, object] = {}

    def update(self, chunk: str) -> None:
        self.last = time.monotonic()
        if self.first is None:
            self.first = self.last
        encoded = chunk.encode("utf-8", "replace")
        self.chars += len(chunk)
        self.bytes += len(encoded)
        self.chunks += 1
        if self.bytes <= self._MAX_DIGEST_BYTES:
            self.payload.extend(encoded)
        elif self.payload:
            self.payload.clear()

    def summary(self) -> Dict[str, object]:
        timings = self.usage.get("timings")
        timings = timings if isinstance(timings, dict) else {}
        details = self.usage.get("prompt_tokens_details")
        details = details if isinstance(details, dict) else {}
        elapsed = (self.last - self.first) * 1000 if self.first is not None and self.last is not None else None
        decode = timings.get("predicted_ms", elapsed)
        tokens = timings.get("predicted_n", self.usage.get("completion_tokens"))
        cached = details.get("cached_tokens", timings.get("cache_n"))
        return {
            "chars": self.chars,
            "bytes": self.bytes,
            "sha256": hashlib.sha256(bytes(self.payload)).hexdigest() if self.bytes <= self._MAX_DIGEST_BYTES else None,
            "chunk_count": self.chunks,
            "ttft_ms": (self.first - self.started) * 1000 if self.first is not None else None,
            "prefill_ms": timings.get("prompt_ms"),
            "decode_ms": decode,
            "tokens_per_second": tokens * 1000 / decode if type(tokens) is int and isinstance(decode, (int, float)) and decode > 0 else None,
            "cached_tokens": cached if type(cached) is int and cached >= 0 else None,
            "cache_hit_tokens": cached if type(cached) is int and cached >= 0 else None,
        }


LLMError = ProviderError
LLMConnectionError = ProviderConnectionError
LLMTimeoutError = ProviderTimeoutError
LLMProtocolError = ProviderProtocolError


class LLMEmptyResponseError(LLMError):
    """Raised when a provider returns no visible response."""


class UnsupportedProviderError(LLMError):
    """Raised when a backend provider is unknown or unsupported."""


class LLMClient:
    """Unified client delegating requests to protocol adapters."""

    LOCAL_BACKENDS = frozenset({"ollama", "lmstudio", "llamacpp", "llama.cpp", "rustingstrata", "strata", "local", "localai", "vllm", "neuralsplice"})

    def __init__(
        self,
        profile: ModelProfile,
        executor=None,
        retry_policy: Optional[RetryPolicy] = None,
        registry: Optional[ProviderRegistry] = None,
        auth_service: Optional[ProviderAuthService] = None,
        endpoint_policy: Optional[ProviderEndpointTrustStore] = None,
        close_provider_sessions: bool = True,
    ):
        self.profile = profile
        self._close_provider_sessions = close_provider_sessions
        self._kitt_session_id = uuid.uuid4().hex[:32]
        self._last_kitt_proxy_capabilities: Optional[KittProxyCapabilities] = None
        self._external_executor = executor is not None
        self._executor = executor or _SHARED_LLM_EXECUTOR
        if retry_policy is not None:
            self.retry_policy = retry_policy
        else:
            backend = (profile.backend or "").strip().lower()
            protocol = (profile.protocol or "").strip().lower()
            if backend == "freellmapi":
                # The gateway already tries many upstream routes. Retry only
                # an explicit 429, once the advertised cooldown has elapsed.
                # Do not replay mixed 502/provider_bad_request failures.
                self.retry_policy = RetryPolicy(RetryConfig(
                    max_retries=1,
                    base_delay_ms=3000,
                    max_delay_ms=120000,
                    retry_timeouts=False,
                    only_rate_limits=True,
                    max_retry_after_seconds=120.0,
                ))
            elif backend == "kitt-inference" or protocol == "kitt-inference":
                # KittInferenceAdapter owns single-layer replay, 409 in_flight wait, and 429/503 Retry-After.
                self.retry_policy = RetryPolicy(RetryConfig(max_retries=0))
            elif backend in {"kitt-reverse-proxy", "kitt-proxy"} or protocol == "kitt-reverse-proxy":
                self.retry_policy = RetryPolicy(RetryConfig(
                    max_retries=2,
                    base_delay_ms=200,
                    max_delay_ms=1500,
                    retry_timeouts=False,
                ))
            elif profile_processing_is_local(profile):
                # A trusted local server that refuses the connection is down, not
                # rate-limited: the cloud default (10 retries, delays up to
                # 60 s) burns ~4 minutes before surfacing that fact, per
                # call. Two short retries still cover a startup race.
                self.retry_policy = RetryPolicy(RetryConfig(
                    max_retries=2,
                    base_delay_ms=250,
                    max_delay_ms=1000,
                    retry_timeouts=False,
                ))
            else:
                self.retry_policy = RetryPolicy()
        self.registry = registry or ProviderRegistry()
        self.auth_service = auth_service or self.registry.auth_service
        self.endpoint_policy = (
            endpoint_policy
            or getattr(self.registry, "endpoint_policy", None)
            or ProviderEndpointTrustStore()
        )

    @property
    def capabilities(self) -> ModelCapabilities:
        """Routing capabilities derived from window + discovered support."""
        from kitt.domain.local_model import capabilities_for_profile

        return capabilities_for_profile(self.profile)

    @property
    def kitt_proxy_capabilities(self) -> Optional[KittProxyCapabilities]:
        """Most recently discovered reverse-proxy contract, if this client used one."""
        return self._last_kitt_proxy_capabilities

    def _is_kitt_proxy(self) -> bool:
        backend = (self.profile.backend or "").strip().lower()
        protocol = (self.profile.protocol or "").strip().lower()
        return protocol == "kitt-reverse-proxy" or backend in {"kitt-reverse-proxy", "kitt-proxy"}

    def _kitt_proxy_session_id(self, session_key: Optional[str]) -> str:
        if session_key:
            return uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"kitt-reverse-proxy:{session_key}",
            ).hex[:32]
        return self._kitt_session_id

    # Backends already known not to be llama.cpp: no native probe, no
    # slot scoping (Ollama/LM Studio/vLLM manage their own KV reuse).
    # RustingStrata answers /props like llama.cpp but has no
    # cache_prompt/id_slot fields: never probe-promote or slot-scope it.
    _NON_LLAMA_LOCAL_BACKENDS = frozenset(
        {"ollama", "lmstudio", "vllm", "rustingstrata", "strata", "kitt-inference", "neuralsplice"})
    _CLOUD_BACKENDS = frozenset({
        "openai", "anthropic", "gemini", "google", "openrouter", "groq",
        "deepseek", "antigravity", "freellmapi", "kitt-reverse-proxy",
        "kitt-proxy", "together", "mistral",
    })

    def _localish_endpoint(self, backend: str, base_url: str) -> bool:
        """Native discovery is automatic only on loopback; LAN is explicit."""
        protocol = (self.profile.protocol or "").strip().lower()
        if (backend in self._NON_LLAMA_LOCAL_BACKENDS or backend in self._CLOUD_BACKENDS
                or protocol in {"rustingstrata", "kitt-inference"}):
            return False
        try:
            host = (urllib.parse.urlsplit(base_url).hostname or "").lower()
        except ValueError:
            return False
        if host == "localhost":
            return True
        import ipaddress

        try:
            if ipaddress.ip_address(host).is_loopback:
                return True
        except ValueError:
            return False
        return (
            is_trusted_lan_profile(self.profile)
            and base_url.rstrip("/") == self.profile.base_url.rstrip("/")
        )

    @staticmethod
    def discover_inference_context(profile, *, client=None):
        """Negotiate only KITT Inference's actual context on a trusted private origin.

        A generic OpenAI-compatible provider may point to KITT Inference. Probe
        only the explicitly selected endpoint, with its existing credentials;
        never expand another service's context from catalog or model-name hints.
        """
        import ipaddress
        from kitt.adapters.providers.backends.kitt_inference import InferenceMetadataError, KittInferenceAdapter
        from kitt.domain.local_model import apply_allocated_context, is_lan_ip

        backend = str(profile.backend or "").strip().lower()
        protocol = str(profile.protocol or "").strip().lower()
        native = backend == "kitt-inference" and protocol in {"", "kitt-inference"}
        generic = protocol in {"openai-compatible", "openai-chat-completions"}
        if not (native or generic) or "proxy" in backend:
            return profile
        try:
            endpoint = urllib.parse.urlsplit(profile.base_url or "")
            host = endpoint.hostname or ""
            if "%" in host:
                return profile
            ip = ipaddress.ip_address(host)
            if (endpoint.scheme not in {"http", "https"} or endpoint.username is not None
                    or endpoint.password is not None or endpoint.query or endpoint.fragment
                    or endpoint.path.rstrip("/") not in {"", "/v1", "/v1/chat/completions", "/chat/completions"}
                    or not (ip.is_loopback or is_lan_ip(str(ip)))):
                return profile
            origin = urllib.parse.urlunsplit((endpoint.scheme, endpoint.netloc, "", "", ""))
            # Check the normalized origin and accepted port before any I/O.
            if endpoint.port is not None and not 0 < endpoint.port <= 65535:
                return profile
        except ValueError:
            return profile
        policy = getattr(client, "endpoint_policy", None) or ProviderEndpointTrustStore()
        if not policy.is_trusted(backend, profile.base_url):
            return profile
        auth = getattr(client, "auth_service", None) or ProviderAuthService()
        api_key = resolve_endpoint_credential(
            auth, backend, profile.base_url, credential_ref=profile.credential_ref,
            raw_secret=profile.api_key, policy=policy,
        )
        registry = getattr(client, "registry", None) if native else None
        adapter = registry.get_adapter_for_protocol("kitt-inference") if registry else KittInferenceAdapter()
        expected_id = None
        try:
            ca_file, expected_id = adapter._resolve_server_meta(adapter.normalize_origin(origin))
            props = adapter.probe_props(origin, api_key=api_key, timeout=0.75, ca_file=ca_file,
                                        expected_server_id=expected_id, force=True)
        except InferenceMetadataError:
            raise
        except ProviderError:
            if native or expected_id:
                raise
            # A generic endpoint need not implement KITT /props. No new
            # capability or context is inferred from an unsupported probe.
            return profile
        actual = adapter.allocated_context(props, profile.model, api_key=api_key,
                                            timeout=0.75, ca_file=ca_file, expected_server_id=expected_id)
        return apply_allocated_context(profile, actual)


    @staticmethod
    def _legacy_context_cap(profile, props):
        """A compatibility probe may clamp, but never expand, an unknown alias."""
        observed = props.context_window
        known = profile.discovered_context_window
        if not observed:
            return known
        if known:
            return min(known, observed)
        if props.model_id == profile.model or (
                type(profile.context_window) is int and 0 < observed < profile.context_window):
            return observed
        return known

    @staticmethod
    def discover_lan_profile(profile, *, api_key=None, policy=None):
        """Read bounded /props once per endpoint TTL, after user-local trust."""
        if not is_trusted_lan_profile(profile):
            if getattr(profile, "trust_local_network", False) is True:
                raise ProviderAuthError(
                    "trust_local_network requires a literal RFC1918/link-local "
                    "endpoint and a supported local backend/protocol"
                )
            return profile
        backend = profile.backend.strip().lower()
        if backend not in {"rustingstrata", "strata", "llamacpp", "llama.cpp", "local", "localai"}:
            return profile
        from dataclasses import replace
        from kitt.adapters.providers.backends.local_server import probe_llamacpp

        origin_policy = policy if policy is not None else ProviderEndpointTrustStore()
        origin_policy.assert_trusted(backend, profile.base_url)
        if policy is None and api_key is None:
            api_key = resolve_endpoint_credential(
                ProviderAuthService(), backend, profile.base_url,
                credential_ref=profile.credential_ref, raw_secret=profile.api_key,
                policy=origin_policy,
            )
        props = probe_llamacpp(profile.base_url, api_key)
        # Strata speaks /props but its automatic cache does not implement
        # llama.cpp cache_prompt/id_slot. Use schema first or the text route;
        # the adapter, never llama.cpp, handles the GBNF fallback.
        if backend in {"rustingstrata", "strata"}:
            from kitt.adapters.providers.backends.rustingstrata import strata_hybrid_model

            return replace(
                profile,
                supports_json=props is not None,
                supports_grammar=props is not None,
                supports_tools=props is not None and profile.supports_tools,
                supports_thinking=profile.supports_thinking or strata_hybrid_model(profile.model),
                discovered_context_window=(
                    props.context_window if props and props.model_id == profile.model
                    else profile.discovered_context_window
                ),
                quantization=(
                    props.quantization if props and props.model_id == profile.model
                    else profile.quantization
                ),
            )
        if props is None:
            return profile
        return replace(profile, supports_json=True, supports_grammar=True,
                       discovered_context_window=LLMClient._legacy_context_cap(profile, props),
                       quantization=(props.quantization or profile.quantization
                                     if props.model_id == profile.model else profile.quantization))

    def _conversation_key(self, session_key, request_metadata=None):
        scope = session_key or (request_metadata or {}).get("conversation_id")
        if not scope:
            return None
        return hashlib.sha256(
            (str(scope) + "|" + self.profile.model).encode("utf-8")
        ).hexdigest()

    def hold_conversation_cache(self, session_key: Optional[str]) -> bool:
        """Pin this conversation's server-side prompt cache (neutral).

        For a pending approval / active turn: the adapter keeps the
        conversation's cache slot reserved instead of letting another
        conversation take it. Best-effort; False when the server has no
        such mechanism. Pair with release_conversation_cache.
        """
        return self._set_conversation_cache_hold(session_key, hold=True)

    def release_conversation_cache(self, session_key: Optional[str]) -> bool:
        return self._set_conversation_cache_hold(session_key, hold=False)

    def warm_session_cache(
        self,
        session_key: Optional[str] = None,
        *,
        prefix_text: str = "",
        prefix_tokens: Optional[int] = None,
        miss_probability: Optional[float] = None,
        use_probability: float = 0.9,
        background: bool = True,
        transport: Optional[Callable[..., None]] = None,
    ) -> Dict[str, object]:
        """Economically preload the local backend for a session (F6).

        One minimal call, only when ``warm_decision`` says the expected
        first-turn miss cost beats the warm cost, only for loopback
        or explicitly trusted LAN profiles, once per session per residency window.
        Never sends user content: Ollama gets the documented empty-prompt
        model load with extended ``keep_alive``; OpenAI-compatible local
        servers get a 1-token ping whose only substantive content is
        ``prefix_text`` (the caller-supplied host frozen prefix, if any)
        as the system message, with ``cache_prompt``/pinned ``id_slot``
        when the server is proven llama.cpp. Runs in a daemon thread by
        default with a short timeout, so the first turn never blocks on
        it; every failure is silent. Returns the decision for telemetry.
        """
        result: Dict[str, object] = {"warmed": False, "reason": "not local"}
        try:
            from kitt.domain.local_model import (
                WARM_KEEP_ALIVE, WARM_TIMEOUT_SECONDS, is_local_profile,
                warm_decision,
            )
            from kitt.prompts import EXECUTION_CONTRACT

            if self._is_kitt_proxy() or not is_local_profile(self.profile):
                return result
            backend = (self.profile.backend or "").strip().lower()
            if backend == "neuralsplice" or (self.profile.protocol or "").strip().lower() == "neuralsplice":
                return {"warmed": False, "reason": "gateway owns cache placement"}
            base_url = (self.profile.base_url or "").strip()
            if not base_url and backend:
                desc = self.registry.get_provider(backend)
                if desc and desc.base_url:
                    base_url = desc.base_url.strip()
            if not base_url:
                result["reason"] = "no endpoint"
                return result
            model_key = f"{backend}|{base_url.rstrip('/')}|{self.profile.model}"
            session_id = f"{model_key}|{session_key or ''}"
            now = time.monotonic()
            with _WARM_LOCK:
                warmed_at = _WARMED_SESSIONS.get(session_id)
                model_warmed_at = _WARMED_MODELS.get(model_key)
            if warmed_at is not None and now - warmed_at < _WARM_RESIDENCY_SECONDS:
                result["reason"] = "already warmed this session"
                return result
            if miss_probability is None:
                resident = (
                    model_warmed_at is not None
                    and now - model_warmed_at < _WARM_RESIDENCY_SECONDS)
                miss_probability = 0.05 if resident else 0.8
            if prefix_tokens is None:
                basis = prefix_text or EXECUTION_CONTRACT
                prefix_tokens = max(1, (len(basis.encode("utf-8")) + 3) // 4)
            decision = warm_decision(
                prefix_tokens=prefix_tokens,
                miss_probability=miss_probability,
                use_probability=use_probability)
            result.update({
                "reason": decision.reason,
                "expected_miss_cost": round(decision.expected_miss_cost, 1),
                "warm_cost": round(decision.warm_cost, 1),
            })
            if not decision.should_warm:
                return result
            with _WARM_LOCK:
                latest = _WARMED_SESSIONS.get(session_id)
                if latest is not None and now - latest < _WARM_RESIDENCY_SECONDS:
                    result["reason"] = "already warmed this session"
                    return result
                for registry, key in ((_WARMED_SESSIONS, session_id),
                                      (_WARMED_MODELS, model_key)):
                    if key not in registry and len(registry) >= _MAX_WARMED:
                        registry.pop(next(iter(registry)))
                    registry[key] = now

            def _send() -> None:
                try:
                    self._send_warm(
                        backend=backend, base_url=base_url,
                        session_key=session_key, prefix_text=prefix_text,
                        keep_alive=WARM_KEEP_ALIVE,
                        timeout=WARM_TIMEOUT_SECONDS, transport=transport)
                except Exception:
                    pass  # warm is best-effort; the turn pays the miss

            if background:
                threading.Thread(
                    target=_send, name="kitt-local-warm", daemon=True).start()
                result["warmed"] = "scheduled"
            else:
                _send()
                result["warmed"] = True
            return result
        except Exception:
            return {"warmed": False, "reason": "warm failed safe"}

    def _send_warm(self, *, backend, base_url, session_key, prefix_text,
                   keep_alive, timeout, transport) -> None:
        import json as _json

        from kitt.adapters.providers.backends.local_server import server_root

        api_key = resolve_endpoint_credential(
            self.auth_service, backend, base_url,
            credential_ref=self.profile.credential_ref,
            policy=self.endpoint_policy,
        )
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        root = server_root(base_url)
        if backend in {"rustingstrata", "strata"}:
            # Warm must never switch the loaded model: naming another
            # known model in a chat request loads it. An unknown name
            # is answered by the loaded model, so only skip when the
            # profile model is a different *known* model. Discovery
            # failure also skips: a warm is never worth a model swap.
            try:
                _req = urllib.request.Request(
                    f"{root}/v1/models", headers=headers)
                with secure_urlopen(
                        _req, timeout=timeout, local_only=True) as _resp:
                    _data = _json.loads(_resp.read(1_000_001).decode("utf-8"))
                _ids = [
                    item.get("id") for item in _data.get("data", [])
                    if isinstance(item, dict) and item.get("id")
                ]
            except Exception:
                return
            if not _ids or self.profile.model != _ids[0]:
                return
        if backend == "ollama" or (
                self.profile.protocol or "").strip().lower() == "ollama-chat":
            # Documented Ollama preload: empty prompt loads the model;
            # extended keep_alive holds residency through idle time.
            url = f"{root}/api/generate"
            payload: Dict[str, object] = {
                "model": self.profile.model, "prompt": "",
                "stream": False, "keep_alive": keep_alive,
            }
        else:
            url = f"{root}/v1/chat/completions"
            messages = []
            if prefix_text:
                messages.append({"role": "system", "content": prefix_text})
            messages.append({"role": "user", "content": "."})
            payload = {
                "model": self.profile.model, "messages": messages,
                "max_tokens": 1, "temperature": 0, "stream": False,
            }
            if backend in {"rustingstrata", "strata"}:
                payload["reasoning_effort"] = "none"
                payload["chat_template_kwargs"] = {"enable_thinking": False, "preserve_thinking": True}
            if self._localish_endpoint(backend, base_url):
                from kitt.adapters.providers.backends.local_server import (
                    acquire_slot, probe_llamacpp,
                )

                props = probe_llamacpp(base_url, api_key)
                if props is not None:
                    payload["cache_prompt"] = True
                    lease = acquire_slot(
                        base_url,
                        self._conversation_key(session_key) or "",
                        props.total_slots)
                    if lease is not None:
                        payload["id_slot"] = lease.slot
                        lease.release()
        if transport is not None:
            transport(url, payload, headers, timeout)
            return
        request = urllib.request.Request(
            url, data=_json.dumps(payload).encode("utf-8"),
            headers=headers, method="POST")
        with secure_urlopen(request, timeout=timeout, local_only=True) as resp:
            resp.read(65536)

    def _set_conversation_cache_hold(self, session_key, *, hold: bool) -> bool:
        backend = (self.profile.backend or "").strip().lower()
        base_url = (self.profile.base_url or "").strip()
        if not base_url and backend:
            desc = self.registry.get_provider(backend)
            if desc and desc.base_url:
                base_url = desc.base_url.strip()
        key = self._conversation_key(session_key)
        if not key or not self._localish_endpoint(backend, base_url):
            return False
        try:
            api_key = resolve_endpoint_credential(
                self.auth_service, backend, base_url,
                credential_ref=self.profile.credential_ref,
                raw_secret=self.profile.api_key, policy=self.endpoint_policy,
            )
            from kitt.adapters.providers.backends.local_server import (
                hold_slot, probe_llamacpp, release_slot,
            )

            if hold:
                props = probe_llamacpp(base_url, api_key)
                if props is None:
                    return False
                return hold_slot(base_url, key, props.total_slots) is not None
            release_slot(base_url, key)
            return True
        except Exception:
            return False  # cache pinning must never break a turn

    @staticmethod
    def exact_token_counter(profile):
        """Server-exact token counter for a profile, or None.

        Neutral callable for the token ledger; which local server (if
        any) provides it is an adapter detail. Fail-safe to None.
        """
        backend = str(getattr(profile, "backend", "") or "").strip().lower()
        if backend in {"kitt-inference", "neuralsplice"} or not profile_processing_is_local(profile):
            return None
        if backend not in {"llamacpp", "llama.cpp", "rustingstrata", "strata", "local", "localai"} and not getattr(
                profile, "supports_grammar", False):
            return None
        try:
            from kitt.adapters.providers.backends.local_server import (
                exact_token_counter,
            )

            base_url = str(getattr(profile, "base_url", "") or "").strip()
            api_key = getattr(profile, "api_key", None)
            if not api_key and getattr(profile, "credential_ref", None) and base_url:
                try:
                    from kitt.adapters.providers.auth import ProviderAuthService

                    api_key = resolve_endpoint_credential(
                        ProviderAuthService(),
                        backend,
                        base_url,
                        credential_ref=profile.credential_ref,
                        raw_secret=api_key,
                    )
                except Exception:
                    return None
            if is_trusted_lan_profile(profile):
                ProviderEndpointTrustStore().assert_trusted(backend, base_url)
            return exact_token_counter(
                base_url or None,
                api_key=api_key,
                model=getattr(profile, "model", None),
            )
        except Exception:
            return None

    def create_kitt_proxy_browser_gateway(
        self,
        session_key: Optional[str] = None,
        *,
        origin_scope: tuple[str, ...] = (),
    ) -> Optional[KittProxyBrowserGateway]:
        if not self._is_kitt_proxy():
            return None
        backend = (self.profile.backend or "").strip().lower() or "kitt-reverse-proxy"
        base_url = (self.profile.base_url or "http://127.0.0.1:3000").strip()
        api_key = resolve_endpoint_credential(
            self.auth_service,
            backend,
            base_url,
            credential_ref=self.profile.credential_ref,
            raw_secret=self.profile.api_key,
            policy=self.endpoint_policy,
        )
        discovered = discover_kitt_proxy_capabilities(
            base_url,
            api_key=api_key,
            timeout=min(1.0, max(0.2, float(self.profile.request_timeout_seconds))),
        )
        self._last_kitt_proxy_capabilities = discovered
        if not discovered.discovered or not discovered.browser_supported:
            return None
        if (
            not discovered.browser_actions
            or not discovered.browser_origin_scope_enforced
            or not discovered.browser_origin_scope_header
            or not origin_scope
        ):
            return None
        return KittProxyBrowserGateway(
            base_url=base_url,
            api_key=api_key,
            session_header=(
                discovered.session_header
                if discovered.accepts_named_sessions is not False
                else None
            ),
            session_id=self._kitt_proxy_session_id(session_key),
            request_id_header=discovered.request_id_header,
            allowed_actions=discovered.browser_actions,
            origin_scope_header=discovered.browser_origin_scope_header,
            origin_scope=origin_scope,
            timeout_seconds=min(
                60.0,
                max(1.0, float(self.profile.request_timeout_seconds)),
            ),
        )

    def close(self):
        """Shut down the owned thread pool executor and close KITT Inference sessions."""
        backend = (getattr(self.profile, "backend", "") or "").strip().lower()
        protocol = (getattr(self.profile, "protocol", "") or "").strip().lower()
        if getattr(self, "_close_provider_sessions", True) and (backend == "kitt-inference" or protocol == "kitt-inference"):
            try:
                adapter = self.registry.get_adapter_for_protocol("kitt-inference")
                base_url = (getattr(self.profile, "base_url", "") or "").strip()
                if base_url and hasattr(adapter, "close_origin"):
                    api_key = None
                    try:
                        api_key = resolve_endpoint_credential(
                            self.auth_service,
                            "kitt-inference",
                            base_url,
                            credential_ref=self.profile.credential_ref,
                            raw_secret=self.profile.api_key,
                            policy=self.endpoint_policy,
                        )
                    except Exception:
                        api_key = None
                    adapter.close_origin(base_url, api_key=api_key)
            except Exception:
                pass
        if (
            self._executor
            and not self._external_executor
            and self._executor is not _SHARED_LLM_EXECUTOR
        ):
            self._executor.shutdown(wait=False, cancel_futures=True)
        self._executor = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def chat(
        self,
        messages: List[Dict[str, str]],
        system_prompt: Optional[str] = None,
        response_format: Optional[str] = None,
        response_schema: Optional[Dict[str, object]] = None,
        think: Optional[bool] = None,
        session_key: Optional[str] = None,
        reasoning_effort: Optional[int] = None,
        route: Optional[str] = None,
        loop_action_budget: int = 4,
        context_envelope: Optional[Dict[str, object]] = None,
        request_metadata: Optional[Dict[str, object]] = None,
        usage_callback: Optional[Callable[[Dict[str, object]], None]] = None,
        attempt_callback: Optional[Callable[[int], None]] = None,
        projected_input_tokens: Optional[int] = None,
        transport_cancellation: TransportCancellation | None = None,
    ) -> str:
        full_text = "".join(
            self.chat_stream(
                messages,
                system_prompt=system_prompt,
                response_format=response_format,
                response_schema=response_schema,
                think=think,
                session_key=session_key,
                reasoning_effort=reasoning_effort,
                route=route,
                loop_action_budget=loop_action_budget,
                context_envelope=context_envelope,
                request_metadata=request_metadata,
                usage_callback=usage_callback,
                attempt_callback=attempt_callback,
                projected_input_tokens=projected_input_tokens,
                **({"transport_cancellation": transport_cancellation} if transport_cancellation is not None else {}),
            )
        )
        if not full_text.strip():
            raise LLMEmptyResponseError("LLM returned empty response.")
        return full_text

    async def achat_stream(
        self,
        messages: List[Dict[str, str]],
        system_prompt: Optional[str] = None,
        response_format: Optional[str] = None,
        response_schema: Optional[Dict[str, object]] = None,
        think: Optional[bool] = None,
        session_key: Optional[str] = None,
        reasoning_effort: Optional[int] = None,
        route: Optional[str] = None,
        loop_action_budget: int = 4,
        context_envelope: Optional[Dict[str, object]] = None,
        request_metadata: Optional[Dict[str, object]] = None,
        usage_callback: Optional[Callable[[Dict[str, object]], None]] = None,
        attempt_callback: Optional[Callable[[int], None]] = None,
        projected_input_tokens: Optional[int] = None,
    ):
        queue: asyncio.Queue = asyncio.Queue(maxsize=128)
        loop = asyncio.get_running_loop()
        sentinel = object()
        stop = threading.Event()
        cancellation = TransportCancellation()

        def enqueue(item):
            if stop.is_set(): return
            pending = asyncio.run_coroutine_threadsafe(queue.put(item), loop)
            try:
                while not stop.is_set():
                    try:
                        pending.result(timeout=.1)
                        return
                    except concurrent.futures.TimeoutError: continue
            finally:
                if not pending.done(): pending.cancel()

        def worker():
            try:
                for chunk in self.chat_stream(
                    messages,
                    system_prompt=system_prompt,
                    response_format=response_format,
                    response_schema=response_schema,
                    think=think,
                    session_key=session_key,
                    reasoning_effort=reasoning_effort,
                    route=route,
                    loop_action_budget=loop_action_budget,
                    context_envelope=context_envelope,
                    request_metadata=request_metadata,
                    usage_callback=usage_callback,
                    attempt_callback=attempt_callback,
                    projected_input_tokens=projected_input_tokens,
                    transport_cancellation=cancellation,
                ):
                    if stop.is_set():
                        break
                    enqueue(("data", chunk))
                enqueue(("done", sentinel))
            except Exception as exc:
                try:
                    enqueue(("error", exc))
                except RuntimeError:
                    pass

        future = self._executor.submit(worker)
        try:
            while True:
                message_type, payload = await queue.get()
                if message_type == "done":
                    break
                if message_type == "error":
                    raise payload
                if message_type == "data":
                    yield payload
        finally:
            stop.set()
            cancellation.cancel()
            if not future.done():
                future.cancel()

    def chat_stream(
        self,
        messages: List[Dict[str, str]],
        system_prompt: Optional[str] = None,
        response_format: Optional[str] = None,
        response_schema: Optional[Dict[str, object]] = None,
        think: Optional[bool] = None,
        session_key: Optional[str] = None,
        reasoning_effort: Optional[int] = None,
        route: Optional[str] = None,
        tool_definitions: Optional[List[Dict[str, object]]] = None,
        loop_action_budget: int = 4,
        context_envelope: Optional[Dict[str, object]] = None,
        request_metadata: Optional[Dict[str, object]] = None,
        usage_callback: Optional[Callable[[Dict[str, object]], None]] = None,
        attempt_callback: Optional[Callable[[int], None]] = None,
        projected_input_tokens: Optional[int] = None,
        transport_cancellation: TransportCancellation | None = None,
    ) -> Generator[str, None, None]:
        cancellation = transport_cancellation or TransportCancellation()
        cancellation.check()
        system_prompt = normalize_execution_system_prompt(system_prompt)
        _caller_response_format = response_format
        _caller_response_schema = response_schema
        if not self.profile.supports_json:
            response_format = None
            response_schema = None

        backend = (self.profile.backend or "").strip().lower()
        base_url = (self.profile.base_url or "").strip()
        if not base_url and backend:
            provider_desc = self.registry.get_provider(backend)
            if provider_desc and provider_desc.base_url:
                base_url = provider_desc.base_url.strip()

        if getattr(self.profile, "trust_local_network", False) is True and not is_trusted_lan_profile(self.profile):
            raise ProviderAuthError(
                "trust_local_network requires a literal RFC1918/link-local "
                "endpoint and a supported local backend/protocol"
            )
        if backend == "neuralsplice" or (self.profile.protocol or "").strip().lower() == "neuralsplice":
            from kitt.adapters.providers.backends.neuralsplice import neuralsplice_origin
            neuralsplice_origin(base_url)
            if not profile_processing_is_local(self.profile):
                raise ProviderAuthError("NeuralSplice LAN use requires an opted-in local profile")
            if backend != "neuralsplice" or (self.profile.protocol or "").strip().lower() not in {"", "neuralsplice"}:
                raise ProviderAuthError("NeuralSplice backend and protocol must match")
        api_key = resolve_endpoint_credential(
            self.auth_service,
            backend,
            base_url,
            credential_ref=self.profile.credential_ref,
            raw_secret=self.profile.api_key,
            policy=self.endpoint_policy,
        )
        effective_profile = self.profile
        if getattr(self.profile, "trust_local_network", False) is True:
            effective_profile = self.discover_lan_profile(
                self.profile, api_key=api_key, policy=self.endpoint_policy)
        base_url_lower = base_url.lower()
        url_path = urllib.parse.urlsplit(base_url_lower).path.rstrip("/")
        is_explicit_openai_path = (
            url_path.endswith("/v1")
            or url_path.endswith("/v1beta")
            or url_path.endswith("/chat/completions")
        )
        if self.profile.protocol:
            adapter = self.registry.get_adapter_for_protocol(self.profile.protocol)
        elif not is_explicit_openai_path and (
            ":11434" in base_url_lower
            or "ollama" in backend
            or "ollama" in base_url_lower
        ):
            adapter = self.registry.get_adapter_for_protocol("ollama-chat")
        elif backend:
            adapter = self.registry.get_adapter_for_provider(backend)
        else:
            adapter = self.registry.get_adapter_for_protocol(
                "openai-chat-completions"
            )

        is_kitt_proxy = self._is_kitt_proxy()
        extra_headers: Dict[str, str] = {}
        if is_kitt_proxy:
            # Route and context are structural. Never infer intent/tool authority
            # by reparsing a textual system prompt.
            contract_route = (
                normalize_agent_route(route)
                if route is not None
                else ("agent-loop" if tool_definitions else "chat")
            )
            extra_headers[AGENT_CONTRACT_HEADER] = AGENT_CONTRACT_VERSION
            extra_headers[AGENT_ROUTE_HEADER] = contract_route

            discovered = discover_kitt_proxy_capabilities(
                base_url,
                api_key=api_key,
                timeout=min(1.0, max(0.2, float(self.profile.request_timeout_seconds))),
            )
            if (
                not discovered.discovered
                and isinstance(adapter, KittReverseProxyAdapter)
                and _wait_for_local_kitt_proxy(base_url, cancellation)
            ):
                # Failed discovery snapshots are cached; never keep an offline
                # result after the local proxy has come online.
                discovered = discover_kitt_proxy_capabilities(
                    base_url,
                    api_key=api_key,
                    timeout=min(1.0, max(0.2, float(self.profile.request_timeout_seconds))),
                    force=True,
                )
            self._last_kitt_proxy_capabilities = discovered
            if discovered.discovered and discovered.agent_contract_version != AGENT_CONTRACT_VERSION:
                raise ProviderProtocolError(
                    f"Reverse Proxy contract is {discovered.agent_contract_version!r}; "
                    f"expected {AGENT_CONTRACT_VERSION}. Update Agent CLI and Reverse Proxy together"
                )
            if contract_route == "agent-loop" and discovered.discovered and "host_execution_state_v1" not in discovered.agentic_features:
                raise ValueError("Reverse Proxy lacks host_execution_state_v1; update Agent CLI and Reverse Proxy together")

            session_id = self._kitt_proxy_session_id(session_key)

            if discovered.discovered:
                session_header = (
                    discovered.session_header
                    if discovered.accepts_named_sessions is not False
                    else None
                )
                request_header = discovered.request_id_header
            else:
                session_header = "X-Kitt-Session-Id"
                request_header = "X-Kitt-Request-Id"

            if session_header:
                extra_headers[session_header] = session_id
            metadata = dict(request_metadata or {})
            metadata.setdefault("max_upstream_attempts", 1)
            if contract_route == "agent-loop":
                # The proxy buffers the full JSON contract until validation.
                # Large WebChat generations must not be cut off at 240 seconds.
                metadata.setdefault("deadline_ms", 900_000)
            metadata["route"] = contract_route
            metadata.setdefault("session_id", session_id)
            request_id = str(metadata.get("request_id") or uuid.uuid4().hex)
            metadata["request_id"] = request_id
            request_metadata = metadata
            if request_header:
                extra_headers[request_header] = request_id

            # WebChat is the sole source of truth for reasoning. The reverse
            # proxy must never receive an agent-side reasoning header or prompt
            # control, even if a legacy caller still supplies reasoning_effort.

        transport_timeout_seconds = (
            max(int(self.profile.request_timeout_seconds), 960)
            if is_kitt_proxy and contract_route == "agent-loop"
            else self.profile.request_timeout_seconds
        )
        from kitt.domain.local_model import (
            DEFAULT_LOCAL_KEEP_ALIVE, default_think, effective_context_window,
            effective_max_output_tokens, is_local_profile,
            native_tools_supported, on_demand_context_window,
            sampling_for_profile, strip_thinking, uses_local_model_budget,
        )
        # Generic local backend that is actually llama.cpp: a validated
        # native probe promotes grammar/JSON capability for this request
        # (fail-safe: no answer, no promotion, previous route stands).
        if (
            not is_kitt_proxy
            and not is_trusted_lan_profile(effective_profile)
            and not getattr(self.profile, "supports_grammar", False)
            and (tool_definitions or _caller_response_schema)
            and self._localish_endpoint(backend, base_url)
        ):
            from dataclasses import replace as _replace_profile

            from kitt.adapters.providers.backends.local_server import (
                probe_llamacpp,
            )

            _props = probe_llamacpp(base_url, api_key)
            if _props is not None:
                effective_profile = _replace_profile(
                    self.profile,
                    supports_grammar=True,
                    supports_json=True,
                    discovered_context_window=self._legacy_context_cap(self.profile, _props),
                    quantization=(
                        _props.quantization
                        or getattr(self.profile, "quantization", None)
                    ),
                )
                if response_schema is None and _caller_response_schema:
                    response_schema = _caller_response_schema
                if response_format is None and _caller_response_format:
                    response_format = _caller_response_format
        _native_tools = bool(tool_definitions) and native_tools_supported(effective_profile)
        # Restricted decoding for local models without native tools: the
        # adapter layer decides schema vs grammar vs text from discovered
        # capabilities. A caller-supplied structured-output schema (aux
        # calls) always wins over the action envelope.
        from kitt.adapters.providers.constrained import select_action_route

        _action_route = select_action_route(effective_profile, tool_definitions)
        if _action_route.kind == "shell":
            _native_tools = False
        _structured_action = (
            _action_route.structured
            and not response_schema
            and response_format != "json"
        )
        if _structured_action and _action_route.schema is not None:
            response_schema = _action_route.schema
            required_type = (request_metadata or {}).get("shell_response_type")
            if _action_route.kind == "shell" and required_type in ("shell", "replace"):
                from kitt.domain.shell_facade import shell_envelope_schema

                response_schema = shell_envelope_schema(required_type=required_type)
        # Explicit caller value wins, then explicit profile config, then
        # the tier default: think=False on action rounds for discovered
        # hybrid models in tiny/small tiers (final no-tool synthesis
        # keeps the server default unless the user configured think).
        _think = think if think is not None else getattr(self.profile, "think", None)
        if _think is None:
            _think = default_think(
                effective_profile, action_round=bool(tool_definitions)
            )
        _preserve_thinking = (
            not is_kitt_proxy
            and backend in {"rustingstrata", "strata"}
            and is_local_profile(effective_profile)
        )
        _think_scope = str(
            session_key
            or (request_metadata or {}).get("conversation_id") or "")
        if _preserve_thinking and _think_scope:
            # Reinsert this session's own think blocks (in-memory only,
            # see _remember_think_blocks) so the rendered prefix matches
            # what the server generated and its prompt cache survives.
            from kitt.domain.local_model import strip_thinking as _strip

            _restored = []
            for _message in messages:
                if (
                    isinstance(_message, dict)
                    and _message.get("role") == "assistant"
                    and isinstance(_message.get("content"), str)
                    and "<think>" not in _message["content"]
                ):
                    _block = _recall_think_blocks(
                        _think_scope, _strip(_message["content"]))
                    if _block:
                        _message = {
                            **_message,
                            "content": _block + _message["content"],
                        }
                _restored.append(_message)
            messages = _restored
        if not is_kitt_proxy and uses_local_model_budget(effective_profile) and not _preserve_thinking:
            # Consumed reasoning never re-enters history, on any route:
            # native-tool normalization strips it, the text route and
            # recovery appends may not. Strip assistant blocks here, at
            # the single wire boundary (copy; caller history untouched).
            messages = [
                (
                    {**message, "content": strip_thinking(message["content"])}
                    if isinstance(message, dict)
                    and message.get("role") == "assistant"
                    and isinstance(message.get("content"), str)
                    and "<think>" in message["content"]
                    else message
                )
                for message in messages
            ]
        _window = 0 if is_kitt_proxy else effective_context_window(effective_profile)
        _max_output = 0 if is_kitt_proxy else effective_max_output_tokens(effective_profile)
        if (
            _window > 0
            and is_local_profile(effective_profile)
            and (backend == "ollama" or (self.profile.protocol or "").strip().lower() == "ollama-chat")
        ):
            # num_ctx on demand from the turn's own input projection
            # (calibrated ledger estimate passed by the caller; absent
            # projection keeps the full window). Only Ollama takes a
            # per-request context size on the wire; llama.cpp n_ctx is
            # server-allocated, so there is no equivalent field to send.
            _window = on_demand_context_window(
                _window, projected_input_tokens, _max_output
            )
            _turn_key = str(
                (request_metadata or {}).get("turn_id") or session_key or ""
            )
            if _turn_key:
                _window = _stabilize_num_ctx(
                    hashlib.sha256(
                        f"{backend}|{base_url}|{self.profile.model}|{_turn_key}".encode()
                    ).hexdigest(),
                    _window,
                )
        trace_enabled = logger.isEnabledFor(TRACE_LEVEL)
        trace_summary = _StreamingTraceSummary() if trace_enabled else None
        trace_chunks = trace_enabled and os.environ.get("KITT_LOG_STREAM_CHUNKS") == "1"

        def record_usage(usage: Dict[str, object]) -> None:
            if trace_summary is not None:
                trace_summary.usage.update(usage)
            if usage_callback is not None:
                usage_callback(usage)

        request = LLMRequest(
            model=self.profile.model,
            messages=messages,
            system_prompt=system_prompt,
            response_format=response_format,
            tool_definitions=list(tool_definitions or ()),
            context_envelope=dict(context_envelope) if context_envelope else None,
            request_metadata=dict(request_metadata) if request_metadata else None,
            usage_callback=record_usage if trace_enabled else usage_callback,
            temperature=self.profile.temperature,
            context_window=_window,
            max_output_tokens=_max_output,
            keep_alive=self.profile.keep_alive or (DEFAULT_LOCAL_KEEP_ALIVE if is_local_profile(effective_profile) else None),
            api_key=api_key,
            base_url=base_url or self.profile.base_url,
            timeout_seconds=transport_timeout_seconds,
            extra_headers=extra_headers,
            prompt_cache_key=(
                hashlib.sha256(
                    (str(session_key or (request_metadata or {}).get("conversation_id"))
                     + "|" + self.profile.model).encode("utf-8")
                ).hexdigest()
                if getattr(self.profile, "supports_prompt_cache", False) is True
                and profile_processing_is_local(self.profile)
                and (session_key or (request_metadata or {}).get("conversation_id"))
                else None
            ),
            conversation_key=(
                self._conversation_key(session_key, request_metadata)
                if not is_kitt_proxy
                and (
                    backend == "kitt-inference"
                    or (self.profile.protocol or "").strip().lower() == "kitt-inference"
                    or self._localish_endpoint(backend, base_url)
                )
                else None
            ),
            response_schema=dict(response_schema) if response_schema else None,
            native_tools=_native_tools,
            structured_action=_structured_action,
            wire_format="shell" if _action_route.kind == "shell" and _structured_action else "json",
            think=_think,
            reasoning_effort=None if is_kitt_proxy else reasoning_effort,
            preserve_thinking=_preserve_thinking,
            # The text-envelope stop sequence only applies to the text
            # route; structured actions have no closing tag to stop on.
            sampling=sampling_for_profile(
                effective_profile,
                native_tools=_native_tools or _structured_action,
            ),
        )
        if trace_enabled:
            trace_event(
                logger,
                "llm.request",
                backend=backend,
                protocol=self.profile.protocol,
                model=self.profile.model,
                base_url=self.profile.base_url,
                route=extra_headers.get(AGENT_ROUTE_HEADER),
                session_key=session_key,
                turn_id=(request_metadata or {}).get("turn_id"),
                system_prompt=summarize_trace_text(system_prompt),
                messages=summarize_trace_messages(messages),
                response_format=response_format,
                tool_definitions_count=(
                    len(tool_definitions)
                    if isinstance(tool_definitions, (list, tuple))
                    else 0
                ),
                context_segments_count=(
                    len(segments)
                    if isinstance(
                        (segments := (context_envelope or {}).get("segments")),
                        (list, tuple),
                    )
                    else 0
                ),
                temperature=self.profile.temperature,
                context_window=request.context_window,
                max_output_tokens=request.max_output_tokens,
                timeout_seconds=transport_timeout_seconds,
                extra_headers=extra_headers,
                api_key=api_key,
            )

        cooldown_key = hashlib.sha256(
            (backend + "\\0" + base_url.rstrip("/") + "\\0" + (api_key or "")).encode()
        ).hexdigest() if backend == "freellmapi" else ""

        def cancellable_stream():
            with cancellation_scope(cancellation):
                if backend == "freellmapi":
                    _FREE_LLM_API_COOLDOWNS.wait(cooldown_key, cancellation)
                try:
                    yield from adapter.stream(request)
                except ProviderRateLimitError as exc:
                    if backend == "freellmapi":
                        # Gate other turns and child agents sharing this
                        # endpoint/credential while this turn retries.
                        _FREE_LLM_API_COOLDOWNS.record(
                            cooldown_key, self.retry_policy.delay_seconds(exc, 0)
                        )
                    raise
        _capture_parts: list = []
        _capture_chars = 0
        outcome = "interrupted"
        try:
            for chunk in self.retry_policy.execute_with_retry(
                cancellable_stream,
                on_attempt=attempt_callback,
                wait_fn=cancellation.wait,
            ):
                if _preserve_thinking and _think_scope and _capture_chars <= 262_144:
                    _capture_parts.append(chunk)
                    _capture_chars += len(chunk)
                if trace_summary is not None:
                    trace_summary.update(chunk)
                if trace_chunks:
                    trace_event(
                        logger,
                        "llm.response.chunk",
                        backend=backend,
                        protocol=self.profile.protocol,
                        model=self.profile.model,
                        route=extra_headers.get(AGENT_ROUTE_HEADER),
                        chunk=summarize_trace_text(chunk),
                    )
                yield chunk
            if _capture_parts:
                _remember_think_blocks(
                    _think_scope, "".join(_capture_parts))
            outcome = "success"
        except Exception as exc:
            outcome = "error"
            if trace_summary is not None:
                trace_event(
                    logger,
                    "llm.response.error",
                    backend=backend,
                    protocol=self.profile.protocol,
                    model=self.profile.model,
                    route=extra_headers.get(AGENT_ROUTE_HEADER),
                    session_key=session_key,
                    turn_id=(request_metadata or {}).get("turn_id"),
                    error=exc,
                )
            raise
        finally:
            if trace_summary is not None:
                trace_event(
                    logger,
                    "llm.response.complete",
                    backend=backend,
                    protocol=self.profile.protocol,
                    model=self.profile.model,
                    route=extra_headers.get(AGENT_ROUTE_HEADER),
                    session_key=session_key,
                    turn_id=(request_metadata or {}).get("turn_id"),
                    outcome=outcome,
                    **trace_summary.summary(),
                )
