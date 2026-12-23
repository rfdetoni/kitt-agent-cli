"""KITT Inference v1 provider adapter (TLS/CA, metadata cache, incremental sessions)."""
from __future__ import annotations

import codecs
import hashlib
import http.client
import ipaddress
import json
import random
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from kitt.adapters.providers.backends.base import (
    _retry_after_seconds,
    handle_http_error,
    is_context_overflow_message,
)
from kitt.adapters.providers.endpoint_security import inference_endpoint_origin
from kitt.adapters.providers.http_security import (
    _ACTIVE_CANCELLATION,
    TransportCancelled,
    close_pooled_connections,
    read_error_body,
    sanitize_remote_text,
    secure_urlopen,
)
from kitt.domain.local_model import is_lan_ip, reasoning_budget_for_effort
from kitt.domain.providers import (
    FinalResponse,
    LLMRequest,
    ModelDescriptor,
    ModelDiscoveryResult,
    ProviderAuthError,
    ProviderCapabilityError,
    ProviderConnectionError,
    ProviderContextOverflowError,
    ProviderDiscoveryStatus,
    ProviderHealth,
    ProviderOutputLimitError,
    ProviderProtocolError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ShellResponse,
)
from kitt.domain.tool_protocol import MAX_PACKED_ACTIONS, format_tool_call_bridge

_MAX_CURSORS = 256
_MAX_RECORDED_REQUEST_IDS = 1024
_DEFAULT_STATIC_TTL = 60.0
_DEFAULT_STATUS_TTL = 2.0
_DEFAULT_BODY_CAP = 16 * 1024 * 1024
_MAX_IN_FLIGHT_WAITS = 5
_MAX_TRANSIENT_RETRIES = 2


class InferenceMetadataError(ProviderProtocolError):
    """A recognized KITT server supplied malformed or incompatible metadata."""


def _is_uuid(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        uuid.UUID(value.strip())
        return True
    except ValueError:
        return False


def _normalize_capabilities(raw: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, list):
        return {item: True for item in raw if isinstance(item, str) and item}
    return None


def _positive_int(value: Any) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _nonneg_float(value: Any) -> Optional[float]:
    if type(value) in (int, float) and 0 <= value <= 1e12:
        return float(value)
    return None


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=False).encode("utf-8")


def _message_digest(msg: Dict[str, Any]) -> str:
    canonical = json.dumps(msg, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _principal_hash(api_key: Optional[str]) -> str:
    if not api_key:
        return "anonymous"
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class InferenceProps:
    origin: str
    server_id: str
    boot_id: str
    loaded_model: Optional[str]
    model_fingerprint: Optional[str]
    context_window: Optional[int]
    session_protocols: Tuple[str, ...]
    capabilities: Dict[str, Any]
    session_limits: Dict[str, int]
    fetched_at: float
    state: Optional[str] = None


@dataclass(frozen=True)
class InferenceStatus:
    origin: str
    server_id: Optional[str]
    boot_id: Optional[str]
    status: str
    active: Optional[int]
    capacity: Optional[int]
    queued: Optional[int]
    estimated_wait_ms: Optional[float]
    prefill_tps: Optional[float]
    decode_tps: Optional[float]
    sample_age_ms: Optional[float]
    latency_ms: float
    fetched_at: float


@dataclass
class _SessionCursor:
    key: Tuple[str, ...]
    origin: str
    session_id: str
    revision: int
    model: str
    model_fingerprint: Optional[str]
    context_window: Optional[int]
    server_id: str
    boot_id: str
    expires_at: float
    message_digests: List[set[str]] = field(default_factory=list)


class KittInferenceAdapter:
    """HTTP/HTTPS v1 adapter for KITT Inference servers."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        static_ttl: float = _DEFAULT_STATIC_TTL,
        status_ttl: float = _DEFAULT_STATUS_TTL,
    ):
        self._clock = clock
        self._static_ttl = max(0.0, float(static_ttl))
        self._status_ttl = max(0.0, float(status_ttl))
        self._lock = threading.RLock()
        self._ssl_cache: Dict[Tuple[str, int], ssl.SSLContext] = {}
        self._props_cache: Dict[str, InferenceProps] = {}
        self._models_cache: Dict[str, Tuple[float, List[ModelDescriptor]]] = {}
        self._status_cache: Dict[str, InferenceStatus] = {}
        self._inflight: Dict[Tuple[str, str], Tuple[threading.Event, List[Any]]] = {}
        self._cursors: Dict[Tuple[str, ...], _SessionCursor] = {}
        self._recorded_request_ids: Dict[str, None] = {}

    # ------------------------------------------------------------------
    # TLS & Origin Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def normalize_origin(base_url: Optional[str]) -> str:
        if not base_url:
            raise ProviderProtocolError("KITT Inference requires an explicit endpoint URL")
        try:
            return inference_endpoint_origin(base_url)
        except ValueError as exc:
            raise ProviderAuthError(str(exc)) from exc

    def _ssl_context(self, origin: str, ca_file: Optional[str]) -> Optional[ssl.SSLContext]:
        if not origin.startswith("https://"):
            return None
        if not ca_file:
            return ssl.create_default_context()
        path = Path(str(ca_file)).expanduser()
        if not path.is_file():
            raise ProviderAuthError(f"Configured CA file does not exist: {ca_file}")
        resolved = str(path.resolve())
        stat_res = path.stat()
        key = (resolved, int(stat_res.st_mtime_ns))
        with self._lock:
            cached = self._ssl_cache.get(key)
            if cached is not None:
                return cached
        ctx = ssl.create_default_context(cafile=resolved)
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.check_hostname = True
        with self._lock:
            if len(self._ssl_cache) >= 32:
                self._ssl_cache.pop(next(iter(self._ssl_cache)))
            self._ssl_cache[key] = ctx
        return ctx

    @staticmethod
    def _headers(api_key: Optional[str], extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {
            "User-Agent": "Kitt-Agent-CLI/kitt-inference-v1",
            "Accept": "application/json",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if extra:
            headers.update(extra)
        return headers

    def _resolve_server_meta(
        self,
        origin: str,
        request_metadata: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        meta = request_metadata or {}
        ca_file = meta.get("ca_file")
        expected_id = meta.get("expected_server_id")
        if ca_file or expected_id:
            return (str(ca_file) if ca_file else None, str(expected_id) if expected_id else None)
        try:
            from kitt.adapters.providers.inference_registry import InferenceRegistry

            entry = InferenceRegistry().find_by_origin(origin)
            if entry is not None:
                return entry.get("ca_file"), entry.get("server_id")
        except Exception:
            pass
        return None, None

    # ------------------------------------------------------------------
    # Coalesced Probing & Cache Management
    # ------------------------------------------------------------------

    def _coalesced(self, key: Tuple[str, str], fn: Callable[[], Any]) -> Any:
        leader = False
        with self._lock:
            pending = self._inflight.get(key)
            if pending is None:
                event = threading.Event()
                box: List[Any] = [None, None]  # [value, error]
                self._inflight[key] = (event, box)
                leader = True
            else:
                event, box = pending
        if leader:
            try:
                box[0] = fn()
            except BaseException as exc:
                box[1] = exc
            finally:
                with self._lock:
                    self._inflight.pop(key, None)
                event.set()
        else:
            event.wait(timeout=30.0)
        if box[1] is not None:
            raise box[1]
        return box[0]

    def _request_json(
        self,
        url: str,
        *,
        method: str = "GET",
        body: Any = None,
        api_key: Optional[str] = None,
        timeout: float = 5.0,
        ca_file: Optional[str] = None,
        origin: str,
    ) -> Tuple[int, Dict[str, Any], float]:
        headers = self._headers(api_key)
        data: Optional[bytes] = None
        if body is not None:
            data = _canonical_json_bytes(body)
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        ctx = self._ssl_context(origin, ca_file)
        started = self._clock()
        try:
            host = urllib.parse.urlsplit(origin).hostname or ""
            try:
                private = ipaddress.ip_address(host).is_loopback or is_lan_ip(host)
            except ValueError:
                private = False
            bounds = {"max_body_bytes": 1024 * 1024} if url.endswith(("/props", "/v1/status", "/v1/models")) else {}
            with secure_urlopen(req, timeout=timeout, context=ctx, local_only=private, **bounds) as resp:
                raw = resp.read().decode("utf-8", "replace")
                latency_ms = max(0.0, (self._clock() - started) * 1000.0)
                parsed = json.loads(raw) if raw.strip() else {}
                if not isinstance(parsed, dict):
                    raise ProviderProtocolError("KITT Inference expected JSON object response")
                return int(resp.status), parsed, latency_ms
        except ssl.SSLError as exc:
            raise ProviderAuthError(f"TLS verification failed for {origin}: {sanitize_remote_text(str(exc))}") from exc
        except urllib.error.HTTPError as exc:
            self._translate_http_error(exc, url)
            raise  # unreachable
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, ssl.SSLError):
                raise ProviderAuthError(f"TLS verification failed for {origin}: {sanitize_remote_text(str(exc.reason))}") from exc
            if isinstance(exc.reason, socket.timeout):
                raise ProviderTimeoutError(f"KITT Inference request timed out at {origin}") from exc
            raise ProviderConnectionError(f"Could not connect to KITT Inference at {origin}: {sanitize_remote_text(str(exc.reason))}") from exc
        except TimeoutError as exc:
            raise ProviderTimeoutError(f"KITT Inference request timed out at {origin}") from exc
        except json.JSONDecodeError as exc:
            raise ProviderProtocolError(f"Malformed JSON from KITT Inference at {origin}") from exc

    @staticmethod
    def _parse_error_payload(body: str) -> Tuple[str, str]:
        try:
            parsed = json.loads(body)
        except Exception:
            return "", sanitize_remote_text(body)
        if not isinstance(parsed, dict):
            return "", sanitize_remote_text(body)
        err = parsed.get("error") if isinstance(parsed.get("error"), dict) else parsed
        code = str(err.get("code") or parsed.get("code") or err.get("type") or parsed.get("type") or "").strip().lower()
        msg = sanitize_remote_text(str(err.get("message") or parsed.get("message") or body))
        return code, msg

    def _translate_http_error(self, exc: urllib.error.HTTPError, url: str) -> None:
        body = read_error_body(exc)
        code, msg = self._parse_error_payload(body)
        if exc.code in (401, 403):
            raise ProviderAuthError(f"Authentication failed ({exc.code}): {msg}") from exc
        if exc.code == 413 or (exc.code in (400, 422) and is_context_overflow_message(msg)):
            raise ProviderContextOverflowError(f"Context limit exceeded ({exc.code}): {msg}") from exc
        if exc.code == 409:
            err = ProviderProtocolError(f"Conflict ({code or '409'}): {msg}")
            setattr(err, "inference_code", code or "conflict")
            raise err from exc
        if exc.code == 410:
            err = ProviderProtocolError(f"Session expired (410): {msg}")
            setattr(err, "inference_code", "session_expired")
            raise err from exc
        if exc.code in (429, 503):
            retry_after = _retry_after_seconds(exc.headers)
            raise ProviderRateLimitError(
                f"KITT Inference busy/rate-limited ({exc.code}): {msg}",
                retry_after=retry_after,
            ) from exc
        handle_http_error(exc, url, body=body)

    def probe_props(
        self,
        base_url: str,
        *,
        api_key: Optional[str] = None,
        timeout: float = 5.0,
        ca_file: Optional[str] = None,
        expected_server_id: Optional[str] = None,
        force: bool = False,
    ) -> InferenceProps:
        origin = self.normalize_origin(base_url)
        now = self._clock()
        if not force:
            with self._lock:
                cached = self._props_cache.get(origin)
                if cached is not None and (now - cached.fetched_at) <= self._static_ttl:
                    if expected_server_id and cached.server_id != expected_server_id:
                        raise ProviderAuthError(
                            f"KITT Inference server_id mismatch at {origin}: "
                            f"expected {expected_server_id}, got {cached.server_id}"
                        )
                    return cached

        def _fetch() -> InferenceProps:
            _status, data, _latency = self._request_json(
                f"{origin}/props",
                api_key=api_key,
                timeout=timeout,
                ca_file=ca_file,
                origin=origin,
            )
            if data.get("provider") != "kitt-inference":
                raise ProviderProtocolError("Incompatible /props contract: expected provider='kitt-inference'")
            if type(data.get("api_version")) is not int or data["api_version"] != 1:
                raise InferenceMetadataError("Incompatible KITT Inference /props API version; expected api_version=1")
            server_id = data.get("server_id")
            boot_id = data.get("boot_id")
            if not _is_uuid(server_id) or not _is_uuid(boot_id):
                raise InferenceMetadataError("KITT Inference /props missing valid server_id/boot_id UUIDs")
            server_id = str(server_id).strip()
            boot_id = str(boot_id).strip()
            if expected_server_id and server_id != expected_server_id:
                raise ProviderAuthError(
                    f"KITT Inference server_id mismatch at {origin}: expected {expected_server_id}, got {server_id}"
                )
            protocols_raw = data.get("session_protocols")
            if not isinstance(protocols_raw, list) or not all(isinstance(p, str) for p in protocols_raw):
                raise InferenceMetadataError("KITT Inference /props missing valid session_protocols")
            caps = _normalize_capabilities(data.get("capabilities"))
            if caps is None:
                raise InferenceMetadataError("KITT Inference /props missing valid capabilities")
            limits_raw = data.get("session_limits")
            if limits_raw is None:
                limits_raw = {}
            elif not isinstance(limits_raw, dict):
                raise InferenceMetadataError("KITT Inference /props has invalid session_limits")
            limits: Dict[str, int] = {}
            for key in ("max_body_bytes", "max_messages", "max_output_tokens", "ttl_seconds", "max_replay_bytes"):
                val = _positive_int(limits_raw.get(key))
                if val is not None:
                    limits[key] = val
            loaded_model = data.get("loaded_model")
            if loaded_model is not None and not isinstance(loaded_model, str):
                loaded_model = None
            fp = data.get("model_fingerprint")
            if fp is not None and not isinstance(fp, str):
                fp = None
            props = InferenceProps(
                origin=origin,
                server_id=server_id,
                boot_id=boot_id,
                loaded_model=loaded_model,
                model_fingerprint=fp,
                context_window=_positive_int(data.get("context_window")),
                session_protocols=tuple(protocols_raw),
                capabilities=caps,
                session_limits=limits,
                fetched_at=self._clock(),
                state=(data["state"] if isinstance(data.get("state"), str) else
                       "invalid" if "state" in data else None),
            )
            with self._lock:
                prev = self._props_cache.get(origin)
                if prev is not None and prev.boot_id != props.boot_id:
                    self._invalidate_origin_sessions_locked(origin)
                if origin not in self._props_cache and len(self._props_cache) >= 64:
                    self._props_cache.pop(next(iter(self._props_cache)))
                self._props_cache[origin] = props
            return props

        return self._coalesced((origin, "props"), _fetch)

    def allocated_context(self, props: InferenceProps, model: str, *, api_key: Optional[str] = None,
                          timeout: float = 0.75, ca_file: Optional[str] = None,
                          expected_server_id: Optional[str] = None) -> int:
        """Only an exact loaded alias in one server epoch owns its allocated context."""
        if props.loaded_model != model:
            raise ProviderProtocolError("KITT Inference selected alias is not loaded; select the exact ready model.")
        state = props.state
        if state is None:
            # Older v1 servers did not include readiness in /props. Confirm
            # status in the same boot epoch, not a model listing/catalog limit.
            status = self.probe_status(
                props.origin, api_key=api_key, timeout=timeout, ca_file=ca_file,
                expected_server_id=expected_server_id, force=True,
            )
            if status.server_id != props.server_id or status.boot_id != props.boot_id:
                raise ProviderProtocolError("KITT Inference changed identity during context discovery.")
            state = status.status
        if state not in {"ready", "busy"}:
            raise ProviderProtocolError("KITT Inference model is not ready; context capacity unavailable.")
        if props.context_window is None or props.context_window > 16 * 1024 * 1024:
            raise ProviderProtocolError("KITT Inference did not report a valid per-slot context capacity.")
        return props.context_window


    def probe_models(
        self,
        base_url: str,
        *,
        api_key: Optional[str] = None,
        timeout: float = 5.0,
        ca_file: Optional[str] = None,
        expected_server_id: Optional[str] = None,
        force: bool = False,
    ) -> Tuple[InferenceProps, List[ModelDescriptor]]:
        origin = self.normalize_origin(base_url)
        props = self.probe_props(
            origin,
            api_key=api_key,
            timeout=timeout,
            ca_file=ca_file,
            expected_server_id=expected_server_id,
            force=force,
        )
        now = self._clock()
        if not force:
            with self._lock:
                cached = self._models_cache.get(origin)
                if cached is not None and (now - cached[0]) <= self._static_ttl:
                    return props, list(cached[1])

        def _fetch() -> List[ModelDescriptor]:
            _status, data, _latency = self._request_json(
                f"{origin}/v1/models",
                api_key=api_key,
                timeout=timeout,
                ca_file=ca_file,
                origin=origin,
            )
            raw_items = data.get("data")
            if not isinstance(raw_items, list):
                raise ProviderProtocolError("KITT Inference /v1/models missing data list")
            models: List[ModelDescriptor] = []
            for item in raw_items:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
                    continue
                mid = item["id"].strip()
                item_caps = _normalize_capabilities(item.get("capabilities")) or {}
                merged_caps = {**props.capabilities, **item_caps}
                loaded = item.get("loaded", props.loaded_model == mid) is True and props.loaded_model == mid
                ctx = props.context_window if loaded else None
                fp = item.get("model_fingerprint")
                if fp is None and props.loaded_model == mid:
                    fp = props.model_fingerprint
                cap_names = tuple(sorted(k for k, v in merged_caps.items() if v is True))
                models.append(
                    ModelDescriptor(
                        provider_id="kitt-inference",
                        id=mid,
                        name=mid,
                        context_window=ctx,
                        max_output_tokens=props.session_limits.get("max_output_tokens"),
                        supports_tools=bool(merged_caps.get("tools", False)),
                        supports_reasoning=bool(merged_caps.get("thinking", False)),
                        supports_thinking=bool(merged_caps.get("thinking", False)),
                        supports_json=bool(merged_caps.get("json_schema", False)),
                        supports_grammar=bool(merged_caps.get("grammar", False)),
                        capabilities=cap_names,
                        raw_metadata={
                            "loaded": loaded,
                            "model_fingerprint": fp,
                            "server_id": props.server_id,
                            "boot_id": props.boot_id,
                            "capabilities": merged_caps,
                        },
                    )
                )
            with self._lock:
                if origin not in self._models_cache and len(self._models_cache) >= 64:
                    self._models_cache.pop(next(iter(self._models_cache)))
                self._models_cache[origin] = (self._clock(), list(models))
            return models

        models = self._coalesced((origin, "models"), _fetch)
        return props, models

    def probe_status(
        self,
        base_url: str,
        *,
        api_key: Optional[str] = None,
        timeout: float = 5.0,
        ca_file: Optional[str] = None,
        expected_server_id: Optional[str] = None,
        force: bool = False,
    ) -> InferenceStatus:
        origin = self.normalize_origin(base_url)
        now = self._clock()
        if not force:
            with self._lock:
                cached = self._status_cache.get(origin)
                if cached is not None and (now - cached.fetched_at) <= self._status_ttl:
                    if expected_server_id and cached.server_id and cached.server_id != expected_server_id:
                        raise ProviderAuthError(
                            f"KITT Inference server_id mismatch at {origin}: "
                            f"expected {expected_server_id}, got {cached.server_id}"
                        )
                    return cached

        def _fetch() -> InferenceStatus:
            _code, data, latency_ms = self._request_json(
                f"{origin}/v1/status",
                api_key=api_key,
                timeout=timeout,
                ca_file=ca_file,
                origin=origin,
            )
            sid = data.get("server_id")
            if expected_server_id and isinstance(sid, str) and sid != expected_server_id:
                raise ProviderAuthError(
                    f"KITT Inference server_id mismatch at {origin}: expected {expected_server_id}, got {sid}"
                )
            raw_status = data.get("state") or data.get("status") or "unavailable"
            status = InferenceStatus(
                origin=origin,
                server_id=str(sid) if isinstance(sid, str) else None,
                boot_id=str(data.get("boot_id")) if isinstance(data.get("boot_id"), str) else None,
                status=str(raw_status).strip().lower(),
                active=_positive_int(data.get("active")) if data.get("active") != 0 else 0,
                capacity=_positive_int(data.get("capacity")),
                queued=_positive_int(data.get("queued")) if data.get("queued") != 0 else 0,
                estimated_wait_ms=_nonneg_float(data.get("estimated_wait_ms")),
                prefill_tps=_nonneg_float(data.get("prefill_tps")),
                decode_tps=_nonneg_float(data.get("decode_tps")),
                sample_age_ms=_nonneg_float(data.get("sample_age_ms")),
                latency_ms=latency_ms,
                fetched_at=self._clock(),
            )
            with self._lock:
                if origin not in self._status_cache and len(self._status_cache) >= 64:
                    self._status_cache.pop(next(iter(self._status_cache)))
                self._status_cache[origin] = status
            return status

        return self._coalesced((origin, "status"), _fetch)

    def list_models(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: float = 5.0,
    ) -> ModelDiscoveryResult:
        try:
            origin = self.normalize_origin(base_url)
            ca_file, expected_id = self._resolve_server_meta(origin)
            _props, models = self.probe_models(
                origin,
                api_key=api_key,
                timeout=timeout,
                ca_file=ca_file,
                expected_server_id=expected_id,
            )
            if not models:
                return ModelDiscoveryResult(status=ProviderDiscoveryStatus.NO_MODELS, models=[])
            return ModelDiscoveryResult(status=ProviderDiscoveryStatus.SUCCESS, models=models)
        except ProviderAuthError as exc:
            return ModelDiscoveryResult(status=ProviderDiscoveryStatus.AUTH_INVALID, message=str(exc))
        except ProviderRateLimitError as exc:
            return ModelDiscoveryResult(status=ProviderDiscoveryStatus.RATE_LIMITED, message=str(exc))
        except ProviderTimeoutError as exc:
            return ModelDiscoveryResult(status=ProviderDiscoveryStatus.TIMEOUT, message=str(exc))
        except ProviderConnectionError as exc:
            return ModelDiscoveryResult(status=ProviderDiscoveryStatus.UNREACHABLE, message=str(exc))
        except ProviderProtocolError as exc:
            return ModelDiscoveryResult(status=ProviderDiscoveryStatus.INVALID_RESPONSE, message=str(exc))

    def health(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: float = 5.0,
    ) -> ProviderHealth:
        try:
            origin = self.normalize_origin(base_url)
            ca_file, expected_id = self._resolve_server_meta(origin)
            st = self.probe_status(
                origin,
                api_key=api_key,
                timeout=timeout,
                ca_file=ca_file,
                expected_server_id=expected_id,
                force=True,
            )
            mapped = {
                "ready": "healthy",
                "idle_unloaded": "healthy",
                "busy": "degraded",
                "loading": "degraded",
                "draining": "degraded",
                "unavailable": "unhealthy",
            }.get(st.status, "unhealthy")
            return ProviderHealth(status=mapped, latency_ms=st.latency_ms, authenticated=True)
        except ProviderAuthError:
            return ProviderHealth(status="unhealthy", authenticated=False, error_code="auth")
        except ProviderTimeoutError:
            return ProviderHealth(status="unreachable", error_code="timeout")
        except ProviderConnectionError:
            return ProviderHealth(status="unreachable", error_code="connection")
        except ProviderProtocolError:
            return ProviderHealth(status="unhealthy", error_code="protocol")

    # ------------------------------------------------------------------
    # Sessions & Streaming Execution
    # ------------------------------------------------------------------

    def _invalidate_origin_sessions_locked(self, origin: str) -> None:
        for key in [k for k, c in self._cursors.items() if c.origin == origin]:
            self._cursors.pop(key, None)

    def _cursor_key(self, origin: str, request: LLMRequest) -> Tuple[str, ...]:
        meta = request.request_metadata or {}
        conv = str(request.conversation_key or meta.get("conversation_id") or "")
        workspace = str(meta.get("workspace_id") or "")
        agent_id = str(meta.get("agent_id") or "")
        projection = str(meta.get("projection_id") or "0")
        return (
            origin,
            conv,
            workspace,
            agent_id,
            _principal_hash(request.api_key),
            request.model,
            projection,
        )

    def _delete_session_best_effort(
        self,
        origin: str,
        session_id: str,
        *,
        api_key: Optional[str],
        ca_file: Optional[str],
        timeout: float = 3.0,
    ) -> None:
        try:
            self._request_json(
                f"{origin}/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
                method="DELETE",
                api_key=api_key,
                timeout=timeout,
                ca_file=ca_file,
                origin=origin,
            )
        except Exception:
            pass

    def delete_session(
        self,
        base_url: str,
        session_id: str,
        *,
        api_key: Optional[str] = None,
        ca_file: Optional[str] = None,
        timeout: float = 5.0,
    ) -> bool:
        origin = self.normalize_origin(base_url)
        self._request_json(
            f"{origin}/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
            method="DELETE",
            api_key=api_key,
            timeout=timeout,
            ca_file=ca_file,
            origin=origin,
        )
        with self._lock:
            for k in [k for k, c in self._cursors.items() if c.origin == origin and c.session_id == session_id]:
                self._cursors.pop(k, None)
        return True

    def cancel_generation(
        self,
        origin: str,
        session_id: str,
        request_id: str,
        *,
        api_key: Optional[str],
        ca_file: Optional[str],
        timeout: float = 3.0,
    ) -> Dict[str, Any]:
        _code, data, _lat = self._request_json(
            f"{origin}/v1/sessions/{urllib.parse.quote(session_id, safe='')}/cancel",
            method="POST",
            body={"request_id": request_id},
            api_key=api_key,
            timeout=timeout,
            ca_file=ca_file,
            origin=origin,
        )
        return data

    def close_origin(
        self,
        base_url: str,
        *,
        api_key: Optional[str] = None,
        ca_file: Optional[str] = None,
    ) -> None:
        origin = self.normalize_origin(base_url)
        with self._lock:
            cursors = [c for c in self._cursors.values() if c.origin == origin]
            self._invalidate_origin_sessions_locked(origin)
            self._props_cache.pop(origin, None)
            self._models_cache.pop(origin, None)
            self._status_cache.pop(origin, None)
        for c in cursors:
            self._delete_session_best_effort(origin, c.session_id, api_key=api_key, ca_file=ca_file)
        parsed = urllib.parse.urlsplit(origin)
        close_pooled_connections(parsed.netloc)

    def close(self) -> None:
        with self._lock:
            cursors = list(self._cursors.values())
            self._cursors.clear()
            self._props_cache.clear()
            self._models_cache.clear()
            self._status_cache.clear()
            self._ssl_cache.clear()
        for c in cursors:
            ca_file, _ = self._resolve_server_meta(c.origin)
            api_key = None
            try:
                from kitt.adapters.providers.auth import ProviderAuthService
                from kitt.adapters.providers.endpoint_security import inference_credential_ref

                api_key = ProviderAuthService().resolve(inference_credential_ref(c.origin))
            except Exception:
                api_key = None
            self._delete_session_best_effort(c.origin, c.session_id, api_key=api_key, ca_file=ca_file)
        close_pooled_connections()

    def _validate_request_capabilities(self, request: LLMRequest, props: InferenceProps, *, session: bool = True) -> Dict[str, Any]:
        caps = props.capabilities
        limits = props.session_limits if session else {}
        generation: Dict[str, Any] = {
            "temperature": request.temperature,
            "stream": True,
        }
        max_out = int(request.max_output_tokens or 0)
        limit_out = limits.get("max_output_tokens")
        if limit_out and max_out > limit_out:
            raise ProviderProtocolError(
                f"Requested max_output_tokens ({max_out}) exceeds server limit ({limit_out})"
            )
        if max_out > 0:
            generation["max_tokens"] = max_out

        if request.sampling:
            for key, val in request.sampling.items():
                generation[key] = val

        if request.response_schema is not None:
            if not caps.get("json_schema", False):
                raise ProviderCapabilityError("KITT Inference server does not announce json_schema capability")
            generation["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "kitt_action", "schema": request.response_schema, "strict": True},
            }
        elif request.response_format == "json":
            if not caps.get("json_schema", False):
                raise ProviderCapabilityError("KITT Inference server does not announce json_schema capability")
            generation["response_format"] = {"type": "json_object"}
        elif request.structured_action and request.wire_format == "json":
            if not caps.get("grammar", False):
                raise ProviderCapabilityError("KITT Inference server does not announce grammar capability")
            from kitt.adapters.providers.constrained import action_envelope_grammar

            generation["grammar"] = action_envelope_grammar(max_actions=MAX_PACKED_ACTIONS)

        if request.wire_format == "shell" and request.structured_action:
            if caps.get("shell") is False:
                raise ProviderCapabilityError("KITT Inference server does not announce shell capability")
            if not ("response_format" in generation or "grammar" in generation):
                if not caps.get("grammar", False):
                    raise ProviderCapabilityError("KITT Inference server does not announce shell grammar capability")
                from kitt.domain.shell_facade import shell_grammar
                generation["grammar"] = shell_grammar(required_type=(request.request_metadata or {}).get("shell_response_type"))

        if request.think is True and not caps.get("thinking", False):
            raise ProviderCapabilityError("KITT Inference server does not announce thinking capability")
        if caps.get("thinking", False):
            effective_think: Optional[bool]
            if request.think is not None:
                effective_think = bool(request.think)
            elif request.reasoning_effort is not None:
                effective_think = int(request.reasoning_effort) > 0
            else:
                effective_think = None
            if effective_think is not None:
                generation["thinking"] = effective_think
                emit_budget = bool(caps.get("thinking_budget", False))
                if not effective_think:
                    generation["reasoning_effort"] = "none"
                    if emit_budget:
                        generation["thinking_budget"] = 0
                else:
                    label, budget = reasoning_budget_for_effort(request.reasoning_effort)
                    if label == "none":
                        label, budget = ("low", 128)
                    generation["reasoning_effort"] = label
                    if emit_budget:
                        generation["thinking_budget"] = budget

        if request.native_tools and request.tool_definitions:
            if not caps.get("tools", False):
                raise ProviderCapabilityError("KITT Inference server does not announce tools capability")
            generation["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                    },
                }
                for t in request.tool_definitions
            ]

        return generation

    @staticmethod
    def _full_messages(request: LLMRequest) -> List[Dict[str, Any]]:
        msgs: List[Dict[str, Any]] = []
        if request.system_prompt:
            msgs.append({"role": "system", "content": request.system_prompt})
        for msg in request.messages:
            if isinstance(msg, dict):
                msgs.append(dict(msg))
        return msgs

    def _create_session(
        self,
        origin: str,
        model: str,
        *,
        api_key: Optional[str],
        ca_file: Optional[str],
        timeout: float,
        props: InferenceProps,
        key: Tuple[str, ...],
    ) -> _SessionCursor:
        req_id = f"create-{secrets.token_hex(12)}"
        _code, data, _lat = self._request_json(
            f"{origin}/v1/sessions",
            method="POST",
            body={"model": model, "request_id": req_id},
            api_key=api_key,
            timeout=timeout,
            ca_file=ca_file,
            origin=origin,
        )
        sid = data.get("session_id")
        if not isinstance(sid, str) or not sid.strip():
            raise ProviderProtocolError("KITT Inference /v1/sessions missing session_id")
        revision = data.get("revision", 0)
        if type(revision) is not int or revision < 0:
            raise ProviderProtocolError("KITT Inference /v1/sessions returned invalid revision")
        known_fingerprint = props.model_fingerprint if props.loaded_model == model else None
        fingerprint = data.get("model_fingerprint")
        if fingerprint is not None and (not isinstance(fingerprint, str) or not 0 < len(fingerprint) <= 128):
            raise ProviderProtocolError("KITT Inference session returned an invalid model fingerprint")
        if known_fingerprint and fingerprint and known_fingerprint != fingerprint:
            self._invalidate_static(origin)
            self._delete_session_best_effort(origin, sid.strip(), api_key=api_key, ca_file=ca_file)
            raise ProviderProtocolError("KITT Inference model changed before session creation; retry selection")
        ttl = _positive_int(data.get("ttl_seconds")) or props.session_limits.get("ttl_seconds") or 300
        cursor = _SessionCursor(
            key=key,
            origin=origin,
            session_id=sid.strip(),
            revision=revision,
            model=model,
            model_fingerprint=fingerprint or known_fingerprint,
            context_window=_positive_int(data.get("context_window")) or props.context_window,
            server_id=props.server_id,
            boot_id=props.boot_id,
            expires_at=self._clock() + float(ttl),
        )
        with self._lock:
            if key not in self._cursors and len(self._cursors) >= _MAX_CURSORS:
                self._cursors.pop(next(iter(self._cursors)))
            self._cursors[key] = cursor
        return cursor

    def _emit_usage_once(
        self,
        request: LLMRequest,
        *,
        request_id: str,
        usage: Optional[Dict[str, Any]],
        timings: Optional[Dict[str, Any]],
        origin: str,
        finish_reason: Optional[str],
        reused_messages: Optional[int] = None,
        observed_ttft_ms: Optional[float] = None,
    ) -> None:
        with self._lock:
            if request_id in self._recorded_request_ids:
                return
            if len(self._recorded_request_ids) >= _MAX_RECORDED_REQUEST_IDS:
                self._recorded_request_ids.pop(next(iter(self._recorded_request_ids)))
            self._recorded_request_ids[request_id] = None

        if isinstance(timings, dict):
            with self._lock:
                prev = self._status_cache.get(origin)
                if prev is not None:
                    self._status_cache[origin] = replace(
                        prev,
                        prefill_tps=_nonneg_float(timings.get("prefill_tps")) or prev.prefill_tps,
                        decode_tps=_nonneg_float(timings.get("decode_tps")) or prev.decode_tps,
                        # Usage did not resample queue/load: don't keep stale
                        # status fresh just because a generation completed.
                    )
        if request.usage_callback is None:
            return
        payload: Dict[str, Any] = dict(usage) if isinstance(usage, dict) else {}
        payload.pop("inference_reused_messages", None)  # adapter-owned, not an upstream claim
        payload.pop("ttft_ms", None)
        if observed_ttft_ms is not None:
            payload["ttft_ms"] = observed_ttft_ms
        if isinstance(timings, dict):
            payload["timings"] = dict(timings)
        payload["request_id"] = request_id
        if finish_reason:
            payload["finish_reason"] = finish_reason
        if reused_messages is not None:
            # These messages were omitted from the wire. It says nothing
            # about whether the engine physically reused their KV rows.
            payload["inference_reused_messages"] = reused_messages
        request.usage_callback(payload)

    def _check_body_and_message_limits(
        self,
        body_bytes: bytes,
        messages: List[Dict[str, Any]],
        limits: Dict[str, int],
    ) -> None:
        max_messages = limits.get("max_messages")
        if max_messages and len(messages) > max_messages:
            raise ProviderContextOverflowError(
                f"Message count ({len(messages)}) exceeds server max_messages ({max_messages})"
            )
        max_body = limits.get("max_body_bytes")
        if max_body and len(body_bytes) > max_body:
            raise ProviderContextOverflowError(
                f"Request body ({len(body_bytes)} bytes) exceeds server max_body_bytes ({max_body})"
            )

    def _execute_sse_or_json(
        self,
        *,
        url: str,
        body_bytes: bytes,
        api_key: Optional[str],
        ca_file: Optional[str],
        origin: str,
        timeout: float,
        stream: bool,
        max_body_bytes: int,
    ) -> Dict[str, Any]:
        headers = self._headers(
            api_key,
            {
                "Content-Type": "application/json",
                "Accept": "text/event-stream" if stream else "application/json",
            },
        )
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
        ctx = self._ssl_context(origin, ca_file)
        request_started = self._clock()
        try:
            with secure_urlopen(
                req,
                timeout=timeout,
                max_body_bytes=max_body_bytes,
                context=ctx,
            ) as resp:
                ctype = str(resp.headers.get("Content-Type") or "").lower()
                if not stream or "application/json" in ctype:
                    raw = resp.read().decode("utf-8", "replace")
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        raise ProviderProtocolError("Expected JSON object from KITT Inference")
                    data.pop("_observed_ttft_ms", None)
                    return data

                # SSE streaming with fragmented UTF-8/JSON safety; buffers until
                # terminal commit + [DONE].
                # ponytail: buffers SSE deltas until terminal commit + [DONE] so mid-stream
                # drop replays cleanly without duplicate output; add a draft-reset stream
                # event if token-by-token UI streaming is needed.
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                content_parts: List[str] = []
                tool_calls: Dict[int, Dict[str, str]] = {}
                terminal: Optional[Dict[str, Any]] = None
                done_seen = False
                finish_reason: Optional[str] = None
                usage: Optional[Dict[str, Any]] = None
                timings: Optional[Dict[str, Any]] = None
                first_delta_ms: Optional[float] = None

                while True:
                    raw_line = resp.readline()
                    if not raw_line:
                        break
                    line = decoder.decode(raw_line, final=False).rstrip("\r\n")
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        done_seen = True
                        break
                    try:
                        event = json.loads(data_str)
                    except json.JSONDecodeError as exc:
                        raise ProviderProtocolError(f"Invalid SSE JSON frame: {exc}") from exc
                    if not isinstance(event, dict):
                        raise ProviderProtocolError("SSE event must be a JSON object")
                    if event.get("error"):
                        raise ProviderProtocolError(
                            f"Stream error: {sanitize_remote_text(str(event.get('error')))}"
                        )
                    if event.get("usage") is not None:
                        usage = event.get("usage")
                    if event.get("timings") is not None:
                        timings = event.get("timings")
                    choices = event.get("choices") or []
                    if isinstance(choices, list) and choices:
                        c0 = choices[0]
                        if isinstance(c0, dict):
                            if c0.get("finish_reason"):
                                finish_reason = str(c0["finish_reason"])
                            delta = c0.get("delta")
                            if isinstance(delta, dict):
                                if first_delta_ms is None and any(delta.get(key) for key in (
                                        "content", "reasoning_content", "reasoning", "tool_calls")):
                                    first_delta_ms = max(0.0, (self._clock() - request_started) * 1000)
                                piece = delta.get("content")
                                if isinstance(piece, str) and piece:
                                    content_parts.append(piece)
                                for tc in delta.get("tool_calls") or ():
                                    if isinstance(tc, dict):
                                        idx = tc.get("index", 0)
                                        entry = tool_calls.setdefault(int(idx), {"id": "", "name": "", "arguments": ""})
                                        if isinstance(tc.get("id"), str) and tc["id"]:
                                            entry["id"] = tc["id"]
                                        fn = tc.get("function") or {}
                                        if isinstance(fn, dict):
                                            if isinstance(fn.get("name"), str):
                                                entry["name"] += fn["name"]
                                            if isinstance(fn.get("arguments"), str):
                                                entry["arguments"] += fn["arguments"]
                            msg = c0.get("message")
                            if isinstance(msg, dict) and isinstance(msg.get("content"), str) and not content_parts:
                                content_parts.append(msg["content"])
                    if event.get("committed") is True or "revision" in event:
                        terminal = event

                tail = decoder.decode(b"", final=True)
                if tail:
                    pass
                if not done_seen:
                    raise ProviderConnectionError("SSE stream closed before [DONE]")
                if terminal is None:
                    terminal = {}
                if not terminal.get("choices"):
                    message: Dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
                    if tool_calls:
                        message["tool_calls"] = [
                            {
                                "id": tool_calls[i]["id"] or f"call_{i}",
                                "type": "function",
                                "function": {"name": tool_calls[i]["name"], "arguments": tool_calls[i]["arguments"]},
                            }
                            for i in sorted(tool_calls)
                        ]
                    terminal = {
                        **terminal,
                        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason or "stop"}],
                    }
                if usage is not None and "usage" not in terminal:
                    terminal["usage"] = usage
                if timings is not None and "timings" not in terminal:
                    terminal["timings"] = timings
                # This is first observed wire delta, not the later delivery
                # of the committed typed response to the caller.
                terminal["_observed_ttft_ms"] = first_delta_ms
                return terminal
        except ssl.SSLError as exc:
            raise ProviderAuthError(f"TLS error on {origin}: {sanitize_remote_text(str(exc))}") from exc
        except urllib.error.HTTPError as exc:
            self._translate_http_error(exc, url)
            raise
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, ssl.SSLError):
                raise ProviderAuthError(f"TLS error on {origin}: {sanitize_remote_text(str(exc.reason))}") from exc
            if isinstance(exc.reason, socket.timeout):
                raise ProviderTimeoutError(f"KITT Inference request timed out at {origin}") from exc
            raise ProviderConnectionError(f"KITT Inference connection dropped at {origin}: {sanitize_remote_text(str(exc.reason))}") from exc
        except (TimeoutError, http.client.IncompleteRead, http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError) as exc:
            raise ProviderConnectionError(f"KITT Inference stream interrupted at {origin}: {sanitize_remote_text(str(exc))}") from exc

    def _emit_result(self, request: LLMRequest, result: Dict[str, Any]) -> Iterator[str]:
        choices = result.get("choices") or []
        if not isinstance(choices, list) or not choices:
            raise ProviderProtocolError("KITT Inference response missing choices")
        c0 = choices[0] if isinstance(choices[0], dict) else {}
        finish_reason = str(c0.get("finish_reason") or "").lower()
        if finish_reason in {"length", "max_tokens"}:
            raise ProviderOutputLimitError("KITT Inference output stopped because max_tokens was reached")
        msg = c0.get("message") if isinstance(c0.get("message"), dict) else {}
        text = str(msg.get("content") or "")
        tool_calls = msg.get("tool_calls") or []
        if tool_calls:
            allowed = {t["name"] for t in request.tool_definitions}
            bridges = []
            for idx, tc in enumerate(tool_calls[:MAX_PACKED_ACTIONS]):
                if not isinstance(tc, dict):
                    raise ProviderProtocolError("Invalid tool call object")
                fn = tc.get("function") or {}
                name = str(fn.get("name") or "")
                if name not in allowed:
                    raise ProviderProtocolError(f"Tool '{name}' outside request allowlist")
                raw_args = fn.get("arguments") or "{}"
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                if not isinstance(args, dict):
                    raise ProviderProtocolError("Tool arguments must be a JSON object")
                bridges.append(format_tool_call_bridge(name, args, str(tc.get("id") or f"call_{idx}")))
            yield "".join(bridges)
            return
        if request.structured_action:
            if request.wire_format == "shell":
                yield ShellResponse(text)
            else:
                from kitt.adapters.providers.constrained import bridge_from_action_envelope

                yield bridge_from_action_envelope(text)
            return
        if request.tool_definitions and text:
            yield FinalResponse(text)
            return
        if text:
            yield text

    def stream(self, request: LLMRequest) -> Iterator[str]:
        origin = self.normalize_origin(request.base_url)
        ca_file, expected_server_id = self._resolve_server_meta(origin, request.request_metadata)
        timeout = max(1.0, float(request.timeout_seconds or 300))
        deadline = self._clock() + timeout

        props = self.probe_props(
            origin,
            api_key=request.api_key,
            timeout=min(10.0, timeout),
            ca_file=ca_file,
            expected_server_id=expected_server_id,
        )
        protocols = set(props.session_protocols)
        # The current kitt-session/1 server has a narrower, experimental wire
        # contract; use its advertised full-chat endpoint for normal agent turns.
        full_chat = props.capabilities.get("full_chat") is True or "full_chat" in protocols
        use_session = "incremental_v1" in protocols or ("kitt-session/1" in protocols and not full_chat)
        generation = self._validate_request_capabilities(request, props, session=use_session)
        meta = request.request_metadata or {}
        if meta.get("stream") is False:
            generation["stream"] = False
        use_stream = bool(generation.get("stream", True))

        if use_session:
            yield from self._stream_incremental_v1(
                request,
                origin=origin,
                props=props,
                generation=generation,
                use_stream=use_stream,
                ca_file=ca_file,
                deadline=deadline,
                timeout=timeout,
            )
            return
        if full_chat:
            yield from self._stream_full_chat(
                request,
                origin=origin,
                props=props,
                generation=generation,
                use_stream=use_stream,
                ca_file=ca_file,
                deadline=deadline,
                timeout=timeout,
            )
            return
        raise ProviderCapabilityError(
            f"KITT Inference server at {origin} supports neither incremental_v1 nor full_chat"
        )

    def _stream_incremental_v1(
        self,
        request: LLMRequest,
        *,
        origin: str,
        props: InferenceProps,
        generation: Dict[str, Any],
        use_stream: bool,
        ca_file: Optional[str],
        deadline: float,
        timeout: float,
    ) -> Iterator[str]:
        full_msgs = self._full_messages(request)
        if not full_msgs:
            raise ProviderProtocolError("Cannot run KITT Inference generation with empty messages")
        key = self._cursor_key(origin, request)
        now = self._clock()

        old_session_to_delete: Optional[str] = None
        with self._lock:
            cursor = self._cursors.get(key)
            # Evict stale/expired/divergent session for same conversation/workspace/agent if projection changed
            if cursor is None:
                conv_prefix = key[:5]  # (origin, conv, workspace, agent, principal)
                for other_key in [k for k in self._cursors if k[:5] == conv_prefix and k != key]:
                    old = self._cursors.pop(other_key, None)
                    if old is not None:
                        old_session_to_delete = old.session_id

        use_existing = False
        if cursor is not None:
            if (
                cursor.server_id == props.server_id
                and cursor.boot_id == props.boot_id
                and cursor.model == request.model
                and (props.loaded_model != request.model or not props.model_fingerprint
                     or props.model_fingerprint == cursor.model_fingerprint)
                and cursor.expires_at > now
                and len(full_msgs) >= len(cursor.message_digests)
            ):
                if all(
                    _message_digest(full_msgs[i]) in cursor.message_digests[i]
                    for i in range(len(cursor.message_digests))
                ):
                    use_existing = True
            if not use_existing:
                with self._lock:
                    self._cursors.pop(key, None)
                old_session_to_delete = cursor.session_id

        if not use_existing:
            cursor = self._create_session(
                origin,
                request.model,
                api_key=request.api_key,
                ca_file=ca_file,
                timeout=min(10.0, max(1.0, deadline - self._clock())),
                props=props,
                key=key,
            )
            append_msgs = full_msgs
        else:
            append_msgs = full_msgs[len(cursor.message_digests):]
        reused_messages = len(full_msgs) - len(append_msgs)

        if old_session_to_delete:
            self._delete_session_best_effort(origin, old_session_to_delete, api_key=request.api_key, ca_file=ca_file)

        request_id = f"gen-{secrets.token_hex(12)}"
        payload = {
            "base_revision": cursor.revision,
            "request_id": request_id,
            "append": append_msgs,
            "generation": generation,
        }
        body_bytes = _canonical_json_bytes(payload)
        self._check_body_and_message_limits(body_bytes, full_msgs, props.session_limits)

        url = f"{origin}/v1/sessions/{urllib.parse.quote(cursor.session_id, safe='')}/generate"
        max_body = props.session_limits.get("max_body_bytes") or _DEFAULT_BODY_CAP
        result = self._send_with_single_replay(
            url=url,
            body_bytes=body_bytes,
            request_id=request_id,
            session_id=cursor.session_id,
            origin=origin,
            api_key=request.api_key,
            ca_file=ca_file,
            use_stream=use_stream,
            max_body=max(max_body, _DEFAULT_BODY_CAP),
            deadline=deadline,
            timeout=timeout,
            cursor_key=key,
        )

        if result.get("committed") is not True:
            raise ProviderProtocolError("KITT Inference generation did not return committed=true")
        new_rev = result.get("revision")
        if type(new_rev) is not int or new_rev <= cursor.revision:
            raise ProviderProtocolError(f"KITT Inference returned invalid revision {new_rev!r}")

        # Advance cursor only after authoritative commit
        choices = result.get("choices") or []
        c0 = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        msg = c0.get("message") if isinstance(c0.get("message"), dict) else {}
        assistant_content = str(msg.get("content") or "")
        from kitt.domain.local_model import strip_thinking

        assistant_digests = {
            _message_digest({"role": "assistant", "content": assistant_content}),
            _message_digest({"role": "assistant", "content": strip_thinking(assistant_content)}),
        }
        if msg.get("tool_calls"):
            assistant_digests.add(_message_digest(msg))
        with self._lock:
            if key in self._cursors and self._cursors[key].session_id == cursor.session_id:
                self._cursors[key].revision = new_rev
                self._cursors[key].message_digests.extend({_message_digest(m)} for m in append_msgs)
                self._cursors[key].message_digests.append(assistant_digests)

        finish_reason = str(c0.get("finish_reason") or "").lower() or None
        self._emit_usage_once(
            request,
            request_id=request_id,
            usage=result.get("usage"),
            timings=result.get("timings"),
            origin=origin,
            finish_reason=finish_reason,
            reused_messages=reused_messages,
            observed_ttft_ms=result.get("_observed_ttft_ms"),
        )
        yield from self._emit_result(request, result)

    def _send_with_single_replay(
        self,
        *,
        url: str,
        body_bytes: bytes,
        request_id: str,
        session_id: Optional[str],
        origin: str,
        api_key: Optional[str],
        ca_file: Optional[str],
        use_stream: bool,
        max_body: int,
        deadline: float,
        timeout: float,
        cursor_key: Optional[Tuple[str, ...]],
    ) -> Dict[str, Any]:
        replayed_drop = False
        transient_retries = 0
        inflight_waits = 0
        token = _ACTIVE_CANCELLATION.get()

        while True:
            if token:
                token.check()
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise ProviderTimeoutError(f"KITT Inference deadline exceeded at {origin}")
            call_timeout = min(timeout, max(0.5, remaining))
            try:
                result = self._execute_sse_or_json(
                    url=url,
                    body_bytes=body_bytes,
                    api_key=api_key,
                    ca_file=ca_file,
                    origin=origin,
                    timeout=call_timeout,
                    stream=use_stream,
                    max_body_bytes=max_body,
                )
                if replayed_drop or transient_retries or inflight_waits:
                    # A replay or retry does not measure original generation TTFT.
                    result.pop("_observed_ttft_ms", None)
                return result
            except TransportCancelled:
                if session_id:
                    try:
                        cancel_resp = self.cancel_generation(
                            origin,
                            session_id,
                            request_id,
                            api_key=api_key,
                            ca_file=ca_file,
                        )
                        if (
                            cancel_resp.get("committed") is True
                            and type(cancel_resp.get("revision")) is int
                            and cursor_key is not None
                        ):
                            with self._lock:
                                cur = self._cursors.get(cursor_key)
                                if cur and cur.session_id == session_id:
                                    cur.revision = max(cur.revision, cancel_resp["revision"])
                    except Exception:
                        pass
                raise
            except ProviderRateLimitError as exc:
                if transient_retries >= _MAX_TRANSIENT_RETRIES:
                    raise
                transient_retries += 1
                delay = exc.retry_after if exc.retry_after is not None else (0.25 * (2 ** (transient_retries - 1)))
                delay += random.uniform(0.0, 0.15)
                if self._clock() + delay >= deadline:
                    raise
                self._wait_or_sleep(delay, token)
            except ProviderConnectionError:
                if session_id is None or replayed_drop:
                    raise
                replayed_drop = True
                delay = random.uniform(0.02, 0.1)
                if self._clock() + delay >= deadline:
                    raise
                self._wait_or_sleep(delay, token)
            except ProviderProtocolError as exc:
                code = getattr(exc, "inference_code", "")
                if code == "in_flight" and inflight_waits < _MAX_IN_FLIGHT_WAITS:
                    inflight_waits += 1
                    delay = min(1.0, 0.05 * (2 ** (inflight_waits - 1))) + random.uniform(0.0, 0.05)
                    if self._clock() + delay >= deadline:
                        raise
                    self._wait_or_sleep(delay, token)
                    continue
                if code in {"model_changed", "session_expired", "revision_conflict"} and cursor_key is not None:
                    with self._lock:
                        self._cursors.pop(cursor_key, None)
                    self._invalidate_static(origin)
                raise

    def _invalidate_static(self, origin: str) -> None:
        with self._lock:
            self._props_cache.pop(origin, None)
            self._models_cache.pop(origin, None)

    @staticmethod
    def _wait_or_sleep(seconds: float, token: Any) -> None:
        if token is not None:
            token.wait(seconds)
        else:
            time.sleep(seconds)

    def _stream_full_chat(
        self,
        request: LLMRequest,
        *,
        origin: str,
        props: InferenceProps,
        generation: Dict[str, Any],
        use_stream: bool,
        ca_file: Optional[str],
        deadline: float,
        timeout: float,
    ) -> Iterator[str]:
        msgs = self._full_messages(request)
        request_id = f"chat-{secrets.token_hex(12)}"
        payload = {
            "model": request.model,
            "request_id": request_id,
            "messages": msgs,
            **generation,
        }
        if "thinking" in payload:
            # Native full-chat uses the OpenAI-compatible template kwargs;
            # incremental providers retain their negotiated legacy field.
            payload["chat_template_kwargs"] = {"enable_thinking": payload.pop("thinking")}
        if use_stream:
            payload["stream_options"] = {"include_usage": True}
        body_bytes = _canonical_json_bytes(payload)
        result = self._send_with_single_replay(
            url=f"{origin}/v1/chat/completions",
            body_bytes=body_bytes,
            request_id=request_id,
            session_id=None,
            origin=origin,
            api_key=request.api_key,
            ca_file=ca_file,
            use_stream=use_stream,
            max_body=_DEFAULT_BODY_CAP,
            deadline=deadline,
            timeout=timeout,
            cursor_key=None,
        )
        choices = result.get("choices") or []
        c0 = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        finish_reason = str(c0.get("finish_reason") or "").lower() or None
        self._emit_usage_once(
            request,
            request_id=request_id,
            usage=result.get("usage"),
            timings=result.get("timings"),
            origin=origin,
            finish_reason=finish_reason,
            observed_ttft_ms=result.get("_observed_ttft_ms"),
        )
        yield from self._emit_result(request, result)
