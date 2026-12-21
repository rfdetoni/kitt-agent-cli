"""Bounded HTTP transport primitives for LLM/provider/OAuth traffic."""
from __future__ import annotations

import contextvars
import http.client
import socket
import threading
import time
from contextlib import contextmanager
import re
import ssl
import urllib.error
import urllib.request
import urllib.parse
from typing import Any

DEFAULT_MAX_BODY_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_LINE_BYTES = 1024 * 1024
MAX_ERROR_BYTES = 32 * 1024

_SECRET_RE = re.compile(
    r"(?i)(bearer\s+[A-Za-z0-9._~+/=-]{8,}|"
    r"\bsk-[A-Za-z0-9_-]{8,}|"
    r"(?:api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;]{4,})"
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class RedirectBlockedError(urllib.error.HTTPError):
    pass


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def _blocked(self, req, fp, code, msg, headers):
        location = headers.get("Location", "") if headers else ""
        try:
            fp.close()
        except Exception:
            pass
        raise RedirectBlockedError(
            req.full_url,
            code,
            f"HTTP redirect blocked ({location[:256]})",
            headers,
            None,
        )

    http_error_301 = _blocked
    http_error_302 = _blocked
    http_error_303 = _blocked
    http_error_307 = _blocked
    http_error_308 = _blocked


class TransportCancelled(RuntimeError):
    pass

class TransportCancellation:
    def __init__(self, *, allow_connection_replay: bool = True):
        self.allow_connection_replay = allow_connection_replay
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._sockets = set()
    def check(self):
        if self._event.is_set(): raise TransportCancelled("Provider request cancelled")
    def track(self, sock):
        with self._lock:
            self.check()
            self._sockets.add(sock)
    def untrack(self, sock):
        with self._lock: self._sockets.discard(sock)
    def cancel(self):
        self._event.set()
        with self._lock: sockets = tuple(self._sockets)
        for sock in sockets:
            try: sock.shutdown(socket.SHUT_RDWR)
            except OSError: pass
    def wait(self, seconds):
        self._event.wait(seconds)
        self.check()

_ACTIVE_CANCELLATION = contextvars.ContextVar("kitt_transport_cancellation", default=None)

@contextmanager
def cancellation_scope(cancellation):
    marker = _ACTIVE_CANCELLATION.set(cancellation)
    try:
        cancellation.check()
        yield
    finally: _ACTIVE_CANCELLATION.reset(marker)

class _CancellableHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        token = _ACTIVE_CANCELLATION.get()
        if token: token.check()
        response_timeout = self.timeout
        self.timeout = min(response_timeout, 10.0)
        try:
            super().connect()
        finally:
            self.timeout = response_timeout
        if token:
            self.sock.settimeout(response_timeout)
            try: token.track(self.sock)
            except TransportCancelled:
                self.close()
                raise

class _CancellableHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        token = _ACTIVE_CANCELLATION.get()
        if token: token.check()
        response_timeout = self.timeout
        self.timeout = min(response_timeout, 10.0)
        try:
            super().connect()
        finally:
            self.timeout = response_timeout
        if token:
            self.sock.settimeout(response_timeout)
            try: token.track(self.sock)
            except TransportCancelled:
                self.close()
                raise

class _ConnectionPool:
    """Thread-safe bounded keep-alive pool for http.client connections."""

    def __init__(self, *, max_total: int = 8, max_per_key: int = 2, idle_ttl: float = 30.0):
        self._max_total = max_total
        self._max_per_key = max_per_key
        self._idle_ttl = idle_ttl
        self._lock = threading.Lock()
        self._buckets: dict[tuple, list[tuple[float, http.client.HTTPConnection]]] = {}

    def _prune_locked(self, now: float) -> list[http.client.HTTPConnection]:
        stale: list[http.client.HTTPConnection] = []
        empty_keys = []
        for key, items in self._buckets.items():
            kept = []
            for ts, conn in items:
                if now - ts > self._idle_ttl or conn.sock is None:
                    stale.append(conn)
                else:
                    kept.append((ts, conn))
            if kept:
                self._buckets[key] = kept
            else:
                empty_keys.append(key)
        for key in empty_keys:
            self._buckets.pop(key, None)
        return stale

    def acquire(self, key: tuple) -> http.client.HTTPConnection | None:
        now = time.monotonic()
        conn = None
        with self._lock:
            stale = self._prune_locked(now)
            items = self._buckets.get(key)
            if items:
                _ts, conn = items.pop()
                if not items:
                    self._buckets.pop(key, None)
        for dead in stale:
            try:
                dead.close()
            except Exception:
                pass
        return conn

    def release(self, key: tuple, conn: http.client.HTTPConnection) -> None:
        if conn.sock is None:
            try:
                conn.close()
            except Exception:
                pass
            return
        now = time.monotonic()
        to_close: list[http.client.HTTPConnection] = []
        with self._lock:
            to_close.extend(self._prune_locked(now))
            bucket = self._buckets.setdefault(key, [])
            if len(bucket) >= self._max_per_key:
                _old_ts, old_conn = bucket.pop(0)
                to_close.append(old_conn)
            total = sum(len(items) for items in self._buckets.values())
            if total >= self._max_total:
                # Evict oldest idle connection across buckets.
                oldest_key = None
                oldest_ts = float("inf")
                for b_key, items in self._buckets.items():
                    if items and items[0][0] < oldest_ts:
                        oldest_ts = items[0][0]
                        oldest_key = b_key
                if oldest_key is not None and self._buckets[oldest_key]:
                    _ev_ts, ev_conn = self._buckets[oldest_key].pop(0)
                    if not self._buckets[oldest_key]:
                        self._buckets.pop(oldest_key, None)
                    to_close.append(ev_conn)
            self._buckets.setdefault(key, []).append((now, conn))
        for dead in to_close:
            try:
                dead.close()
            except Exception:
                pass

    def close_host(self, host: str) -> None:
        target = (host or "").strip().lower()
        if not target:
            return
        with self._lock:
            to_close: list[http.client.HTTPConnection] = []
            for key in [k for k in self._buckets if len(k) >= 2 and str(k[1]).lower() == target]:
                to_close.extend(conn for _ts, conn in self._buckets.pop(key, []))
        for conn in to_close:
            try:
                conn.close()
            except Exception:
                pass

    def close_all(self) -> None:
        with self._lock:
            conns = [conn for items in self._buckets.values() for _ts, conn in items]
            self._buckets.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass


_HTTP_POOL = _ConnectionPool()


def close_pooled_connections(host: str | None = None) -> None:
    """Close pooled HTTP(S) keep-alive connections globally or for one host."""
    if host:
        _HTTP_POOL.close_host(host)
    else:
        _HTTP_POOL.close_all()


def _pooled_do_open(
    handler: urllib.request.AbstractHTTPHandler,
    http_class,
    req: urllib.request.Request,
    *,
    local_only: bool,
    cancellable: bool,
    **http_conn_args,
):
    if req.has_proxy() or getattr(req, "_tunnel_host", None):
        return urllib.request.AbstractHTTPHandler.do_open(handler, http_class, req, **http_conn_args)
    host = req.host
    if not host:
        raise urllib.error.URLError("no host given")

    headers = dict(req.unredirected_hdrs)
    headers.update({k: v for k, v in req.headers.items() if k not in headers})
    if not any(k.lower() == "connection" for k in headers):
        headers["Connection"] = "keep-alive"
    headers = {name.title(): val for name, val in headers.items()}

    timeout = req.timeout
    scheme = "https" if issubclass(http_class, http.client.HTTPSConnection) else "http"
    pool_key = (scheme, host, local_only, cancellable, http_conn_args.get("context"))
    token = _ACTIVE_CANCELLATION.get()
    can_retry_stale = (
        (token is None or token.allow_connection_replay)
        and (req.data is None or isinstance(req.data, (bytes, bytearray)))
    )

    for attempt in range(2):
        conn = _HTTP_POOL.acquire(pool_key) if attempt == 0 else None
        reused = conn is not None
        if reused:
            try:
                if token:
                    token.check()
                conn.timeout = timeout
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
                    if token:
                        token.track(conn.sock)
            except TransportCancelled:
                conn.close()
                raise
            except OSError:
                conn.close()
                conn = None
                reused = False
        if conn is None:
            conn = http_class(host, timeout=timeout, **http_conn_args)
            conn.set_debuglevel(handler._debuglevel)

        try:
            try:
                conn.request(
                    req.get_method(),
                    req.selector,
                    req.data,
                    headers,
                    encode_chunked=req.has_header("Transfer-encoding"),
                )
            except OSError as err:
                raise urllib.error.URLError(err) from err
            r = conn.getresponse()
            break
        except TransportCancelled:
            if token and conn.sock is not None:
                token.untrack(conn.sock)
            conn.close()
            raise
        except (
            http.client.RemoteDisconnected,
            http.client.BadStatusLine,
            ConnectionResetError,
            BrokenPipeError,
            urllib.error.URLError,
        ):
            if token and conn.sock is not None:
                token.untrack(conn.sock)
            conn.close()
            if reused and can_retry_stale and attempt == 0:
                continue
            raise
        except BaseException:
            if token and conn.sock is not None:
                token.untrack(conn.sock)
            conn.close()
            raise

    r.url = req.get_full_url()
    r.msg = r.reason
    if 200 <= r.status < 300 and not getattr(r, "will_close", True) and conn.sock is not None:
        released = False
        sock_ref = conn.sock

        def _release(reusable: bool) -> None:
            nonlocal released
            if released:
                return
            released = True
            if token and sock_ref is not None:
                token.untrack(sock_ref)
            if (
                reusable
                and not getattr(r, "will_close", True)
                and r.isclosed()
                and conn.sock is not None
            ):
                _HTTP_POOL.release(pool_key, conn)
            else:
                conn.close()

        r._kitt_pool_release = _release
    else:
        if token and conn.sock is not None:
            token.untrack(conn.sock)
        if conn.sock:
            conn.sock.close()
            conn.sock = None
    return r


class _PooledHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, *, local_only: bool = False, cancellable: bool = False):
        super().__init__()
        self._local_only = local_only
        self._cancellable = cancellable

    def http_open(self, req):
        conn_cls = _CancellableHTTPConnection if self._cancellable else http.client.HTTPConnection
        return _pooled_do_open(
            self, conn_cls, req, local_only=self._local_only, cancellable=self._cancellable,
        )


class _PooledHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, *, local_only: bool = False, cancellable: bool = False, context: ssl.SSLContext | None = None):
        super().__init__(context=context)
        self._local_only = local_only
        self._cancellable = cancellable

    def https_open(self, req):
        conn_cls = _CancellableHTTPSConnection if self._cancellable else http.client.HTTPSConnection
        return _pooled_do_open(
            self, conn_cls, req, local_only=self._local_only, cancellable=self._cancellable,
            context=self._context,
        )


class _CancellableHTTPHandler(_PooledHTTPHandler):
    def __init__(self, *, local_only: bool = False):
        super().__init__(local_only=local_only, cancellable=True)


class _CancellableHTTPSHandler(_PooledHTTPSHandler):
    def __init__(self, *, local_only: bool = False, context: ssl.SSLContext | None = None):
        super().__init__(local_only=local_only, cancellable=True, context=context)


_CANCELLABLE_OPENER = urllib.request.build_opener(
    _NoRedirectHandler(), _CancellableHTTPHandler(), _CancellableHTTPSHandler(),
)
_OPENER = urllib.request.build_opener(
    _NoRedirectHandler(), _PooledHTTPHandler(), _PooledHTTPSHandler(),
)
_LOCAL_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirectHandler(),
    _PooledHTTPHandler(local_only=True), _PooledHTTPSHandler(local_only=True),
)
_LOCAL_CANCELLABLE_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirectHandler(),
    _CancellableHTTPHandler(local_only=True), _CancellableHTTPSHandler(local_only=True),
)


def _abort_response(response) -> None:
    release_fn = vars(response).get("_kitt_pool_release") if hasattr(response, "__dict__") else None
    try:
        response.close()
    finally:
        if callable(release_fn):
            release_fn(reusable=False)


class BoundedHTTPResponse:
    def __init__(self, response, max_body_bytes: int, max_line_bytes: int):
        self._response = response
        self._cancellation = _ACTIVE_CANCELLATION.get()
        self._socket = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
        self._max_body_bytes = max(1, int(max_body_bytes))
        self._max_line_bytes = max(1, int(max_line_bytes))
        self._seen = 0
        self._poisoned = False
        length = response.headers.get("Content-Length") if getattr(response, "headers", None) else None
        if length:
            try:
                if int(length) > self._max_body_bytes:
                    _abort_response(response)
                    raise ValueError("HTTP response exceeds configured size limit")
            except ValueError:
                # Invalid Content-Length is not trusted; streaming accounting remains authoritative.
                if str(length).strip().isdigit():
                    raise

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._response, name)

    def close(self):
        release_fn = vars(self._response).get("_kitt_pool_release") if hasattr(self._response, "__dict__") else None
        drained = False
        isclosed_fn = vars(type(self._response)).get("isclosed") or (
            getattr(self._response, "isclosed", None) if release_fn is not None else None
        )
        if release_fn is not None and callable(isclosed_fn):
            try:
                drained = bool(self._response.isclosed())
            except Exception:
                drained = False
        cancelled = bool(
            self._cancellation
            and getattr(self._cancellation, "_event", None) is not None
            and self._cancellation._event.is_set()
        )
        try:
            return self._response.close()
        finally:
            if self._cancellation and self._socket:
                self._cancellation.untrack(self._socket)
            if callable(release_fn):
                release_fn(reusable=(not self._poisoned and not cancelled and drained))

    def _account(self, data: bytes) -> bytes:
        if self._cancellation:
            try:
                self._cancellation.check()
            except BaseException:
                self._poisoned = True
                raise
        self._seen += len(data)
        if self._seen > self._max_body_bytes:
            self._poisoned = True
            self.close()
            raise ValueError("HTTP response exceeds configured size limit")
        return data

    def read(self, amt: int = -1) -> bytes:
        remaining = self._max_body_bytes - self._seen
        if remaining < 0:
            raise ValueError("HTTP response exceeds configured size limit")
        if amt is None or amt < 0:
            data = self._response.read(remaining + 1)
            return self._account(data)
        data = self._response.read(min(int(amt), remaining + 1))
        return self._account(data)

    def readline(self, limit: int = -1) -> bytes:
        remaining = self._max_body_bytes - self._seen
        line_limit = min(self._max_line_bytes + 1, remaining + 1)
        if limit is not None and limit >= 0:
            line_limit = min(line_limit, int(limit))
        data = self._response.readline(line_limit)
        if len(data) > self._max_line_bytes:
            self._poisoned = True
            self.close()
            raise ValueError("HTTP response line exceeds configured size limit")
        return self._account(data)

    def __iter__(self):
        while True:
            line = self.readline()
            if not line:
                return
            yield line


def _build_opener(*, local_only: bool, cancellable: bool, context: ssl.SSLContext | None = None):
    handlers = []
    if local_only:
        handlers.append(urllib.request.ProxyHandler({}))
    handlers.append(_NoRedirectHandler())
    handlers.append(_CancellableHTTPHandler(local_only=local_only) if cancellable else _PooledHTTPHandler(local_only=local_only))
    handlers.append(
        _CancellableHTTPSHandler(local_only=local_only, context=context)
        if cancellable
        else _PooledHTTPSHandler(local_only=local_only, context=context)
    )
    return urllib.request.build_opener(*handlers)


def secure_urlopen(
    request,
    timeout: float = 10.0,
    *,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    local_only: bool = False,
    context: ssl.SSLContext | None = None,
):
    token = _ACTIVE_CANCELLATION.get()
    if token: token.check()
    # A literal private/link-local model origin must never inherit an
    # environment proxy: the proxy could otherwise receive workspace data.
    if not local_only:
        from kitt.domain.local_model import is_lan_ip

        url = request.full_url if isinstance(request, urllib.request.Request) else request
        if isinstance(url, str):
            local_only = is_lan_ip(urllib.parse.urlsplit(url).hostname or "")
    if context is not None:
        if not isinstance(context, ssl.SSLContext) or context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
            raise ValueError("TLS SSLContext must enforce certificate verification and hostname checks")
        opener = _build_opener(local_only=local_only, cancellable=bool(token), context=context)
    else:
        opener = (
            (_LOCAL_CANCELLABLE_OPENER if token else _LOCAL_OPENER)
            if local_only else (_CANCELLABLE_OPENER if token else _OPENER)
        )
    response = opener.open(request, timeout=timeout)
    sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    if token and sock:
        try:
            token.check()
            sock.settimeout(timeout)
        except BaseException:
            _abort_response(response)
            token.untrack(sock)
            raise
    return BoundedHTTPResponse(response, max_body_bytes, max_line_bytes)


def read_error_body(error: urllib.error.HTTPError, max_bytes: int = MAX_ERROR_BYTES) -> str:
    cached = getattr(error, "_cached_body", None)
    if isinstance(cached, str):
        return cached
    try:
        raw = error.read(max_bytes + 1)
    except Exception:
        return ""
    if len(raw) > max_bytes:
        raw = raw[:max_bytes]
    body = sanitize_remote_text(raw.decode("utf-8", "replace"))
    try:
        object.__setattr__(error, "_cached_body", body)
    except Exception:
        try:
            setattr(error, "_cached_body", body)
        except Exception:
            pass
    return body


def sanitize_remote_text(text: str, max_chars: int = 4096) -> str:
    clean = _CONTROL_RE.sub(" ", str(text or ""))
    clean = _SECRET_RE.sub("[REDACTED]", clean)
    clean = " ".join(clean.split())
    if len(clean) > max_chars:
        clean = clean[:max_chars] + "…"
    return clean
