"""Optional, operator-trusted Browserless BAP adapter for public research.

No SDK import until a rendered page is requested. Remote network isolation is
an operator responsibility; local DNS validation alone cannot fence a browser.
"""
from __future__ import annotations

import importlib
import importlib.util
import ipaddress
import os
import re
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from kitt.adapters.providers.public_web_security import _public_url, _resolve, _clean

SDK_VERSION = "0.5.1"
DEFAULT_ENDPOINT = "wss://production-sfo.browserless.io/chromium/bql"
MAX_MESSAGE_BYTES = 1024 * 1024
MAX_MARKDOWN_BYTES = 512 * 1024
MAX_RENDER_SECONDS = 25
_SLOTS = threading.BoundedSemaphore(2)


@dataclass(frozen=True)
class BrowserlessConfig:
    endpoint: str
    token: str = field(repr=False)

    @classmethod
    def from_env(cls):
        mode = os.environ.get("KITT_BROWSERLESS", "off").strip().lower()
        if mode in {"off", "false", "0", ""}:
            return None
        if mode not in {"auto", "on"}:
            raise ValueError("Invalid KITT_BROWSERLESS mode")
        # Do not infer trust from discovery, workspace settings or a model.
        if os.environ.get("KITT_BROWSERLESS_ISOLATED", "").strip() != "1":
            raise ValueError("Browserless requires an operator-confirmed public-only network")
        endpoint = os.environ.get("KITT_BROWSERLESS_ENDPOINT", DEFAULT_ENDPOINT).strip()
        token = os.environ.get("KITT_BROWSERLESS_TOKEN", "")
        if (not re.fullmatch(r"[A-Za-z0-9_.~+/=-]{8,512}", token)
                or len(endpoint) > 2048 or any(ord(c) <= 32 or ord(c) == 127 for c in endpoint)
                or "\\" in endpoint):
            raise ValueError("Invalid Browserless endpoint or missing token")
        try:
            parsed = urlsplit(endpoint)
            host, port = parsed.hostname, parsed.port
        except ValueError:
            raise ValueError("Invalid Browserless endpoint") from None
        if (not host or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or parsed.path not in {"/chromium/bql", "/chrome/bql"}
                or parsed.scheme not in {"ws", "wss"} or port == 0):
            raise ValueError("Browserless requires a token-free ws(s) Chromium/Chrome BQL endpoint")
        if parsed.scheme == "ws":
            # Plaintext allowed only on explicit loopback, never a LAN hostname.
            try:
                if not ipaddress.ip_address(host).is_loopback:
                    raise ValueError()
            except ValueError:
                raise ValueError("Remote Browserless endpoints require WSS") from None
        return cls(endpoint, token)


def status():
    try:
        configured = BrowserlessConfig.from_env()
        return {"enabled": configured is not None,
                "sdk_available": importlib.util.find_spec("browserless_bap") is not None,
                "network_isolation_attested": configured is not None,
                "endpoint": configured.endpoint if configured else None}
    except (ValueError, ImportError):
        return {"enabled": False, "error": "Browserless configuration or SDK unavailable"}


def _load_sdk():
    try:
        return importlib.import_module("browserless_bap.sync_api")
    except ImportError:
        raise ValueError(f"Install optional browserless-bap=={SDK_VERSION} in the KITT environment") from None


def fetch(url: str, config: BrowserlessConfig, *, sdk=None):
    """One isolated rendered read, capped message size; SDK owns socket cleanup."""
    url = _public_url(url)
    deadline = time.monotonic() + MAX_RENDER_SECONDS
    _resolve(urlsplit(url).hostname, deadline)
    if not _SLOTS.acquire(timeout=1):
        raise ValueError("Browserless renderer is busy")
    try:
        sdk = sdk or _load_sdk()
        try:
            with sdk.Browserless.connect(
                browser_ws_endpoint=config.endpoint, token=config.token,
                timeout=4000, connect_timeout=3000, max_message_size=MAX_MESSAGE_BYTES,
            ) as browser:
                with browser.page() as page:
                    # Reject bulky resources and common mutating HTTP methods.
                    # This is defense in depth, not a substitute for server egress ACLs.
                    page.reject(type=["image", "media", "font", "websocket", "ping"],
                                method=["POST", "PUT", "PATCH", "DELETE", "CONNECT", "TRACE"],
                                operator="or")
                    response = page.goto(url, timeout=5000, remote_response_metadata=True)
                    if not isinstance(response, dict) or not isinstance(response.get("status"), int):
                        raise ValueError("Invalid Browserless navigation result")
                    if not 200 <= response["status"] < 300:
                        raise ValueError("Browserless page did not return a successful status")
                    remote_ip = response.get("ip")
                    if remote_ip is not None:
                        ip = ipaddress.ip_address(remote_ip)
                        if not ip.is_global or ip.is_multicast or ip.is_reserved:
                            raise ValueError("Browserless returned a non-public remote address")
                    final = _public_url(response.get("url"))
                    _resolve(urlsplit(final).hostname, deadline)
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Browserless deadline exceeded")
                    content = page.markdown(selector="body", timeout=3000, visible=True)
                    # Verify again after extraction, because client-side navigation may occur.
                    current = _public_url(page.url())
                    if current != final:
                        raise ValueError("Browserless page changed during extraction")
                    if not isinstance(content, dict) or not isinstance(content.get("markdown"), str):
                        raise ValueError("Invalid Browserless Markdown response")
                    markdown = content["markdown"]
                    # A malicious server must not echo our credential into model context.
                    markdown = markdown.replace(config.token, "[REDACTED]")
                    if len(config.token) >= 4 and config.token in final:
                        raise ValueError("Browserless returned an unsafe URL")
                    markdown = _clean(markdown)
                    encoded = markdown.encode("utf-8")
                    truncated = len(encoded) > MAX_MARKDOWN_BYTES
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Browserless deadline exceeded")
                    return final, "text/markdown", encoded[:MAX_MARKDOWN_BYTES].decode("utf-8", "ignore"), truncated
        except Exception:
            # SDK exceptions can embed a token-bearing WebSocket URL.
            raise ValueError("Browserless rendered read failed; verify endpoint, network policy and SDK") from None
    finally:
        _SLOTS.release()


def discover(*, wait_seconds=2.0):
    """List explicitly advertised LAN candidates; never trust or connect to them."""
    from zeroconf import ServiceBrowser, Zeroconf

    service = "_browserless._tcp.local."
    lock = threading.Lock()
    names = set()

    class Listener:
        def add_service(self, zc, service_type, name):
            with lock:
                if len(names) < 8:
                    names.add(name)

        def update_service(self, zc, service_type, name):
            self.add_service(zc, service_type, name)

        def remove_service(self, zc, service_type, name):
            with lock:
                names.discard(name)

    candidates = []
    zc = Zeroconf()
    try:
        browser = ServiceBrowser(zc, service, Listener())
        try:
            time.sleep(max(0.0, min(float(wait_seconds), 3.0)))
            with lock:
                observed = sorted(names)
            deadline = time.monotonic() + 2.0
            for name in observed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                info = zc.get_service_info(service, name, timeout=min(250, int(remaining * 1000)))
                if info is None or not info.server or not 1 <= info.port <= 65535:
                    continue
                host = info.server.rstrip(".")
                if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
                    continue
                candidates.append({"endpoint": f"wss://{host}:{info.port}/chromium/bql",
                                   "trusted": False})
        finally:
            browser.cancel()
    finally:
        zc.close()
    return candidates
