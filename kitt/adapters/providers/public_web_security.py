"""Shared URL validation, DNS policy and untrusted public-web text sanitization."""
from __future__ import annotations

import ipaddress
import re
import socket
import threading
import time
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from kitt.domain.sensitive_data import SensitiveDataScanner

MAX_URL = 2048
_DNS_SLOTS = threading.BoundedSemaphore(4)
_TRANSLATION_NETS = tuple(map(ipaddress.ip_network, ("64:ff9b::/96", "64:ff9b:1::/48")))
_BLOCKED_HOSTS = (".localhost", ".local", ".internal", ".home.arpa", ".onion")


def _public_url(raw: str, *, allow_query: bool = False) -> str:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_URL:
        raise ValueError("Expected a bounded public HTTPS URL")
    if any(ord(c) <= 32 or ord(c) == 127 for c in raw) or "\\" in raw:
        raise ValueError("Invalid URL characters")
    try:
        p = urlsplit(raw)
        host = (p.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
        port = p.port
    except (UnicodeError, ValueError):
        raise ValueError("Invalid public HTTPS URL") from None
    if (p.scheme != "https" or not host or p.username is not None or p.password is not None
            or port not in (None, 443) or "." not in host or host.endswith(_BLOCKED_HOSTS)):
        raise ValueError("Only public HTTPS hosts on port 443 are supported")
    if p.query and not allow_query:
        raise ValueError("Public page URLs must not carry query parameters")
    if SensitiveDataScanner.scan_and_redact(unquote(raw)).has_sensitive:
        raise ValueError("URL contains possible secrets")
    # Disallow IP literals, alternate numeric forms and Unicode host ambiguity.
    if not re.fullmatch(r"[a-z0-9.-]+", host) or not re.search(r"[a-z]", host.rsplit(".", 1)[-1]):
        raise ValueError("A public DNS hostname is required")
    return urlunsplit(("https", host, quote(p.path or "/", safe="/%:@!$&'()*+,;=-._~"), p.query, ""))


def _resolve(host: str, deadline: float) -> list[tuple]:
    # DNS has no stdlib timeout. Bound both waiting time and outstanding workers.
    if not _DNS_SLOTS.acquire(timeout=max(0, deadline - time.monotonic())):
        raise TimeoutError("DNS capacity exhausted")
    done = threading.Event()
    result = []
    def worker():
        try:
            result.append(socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
        except OSError as exc:
            result.append(exc)
        finally:
            _DNS_SLOTS.release()
            done.set()
    try:
        threading.Thread(target=worker, daemon=True).start()
    except BaseException:
        _DNS_SLOTS.release()
        raise
    if not done.wait(max(0, deadline - time.monotonic())):
        raise TimeoutError("DNS lookup timed out")
    if isinstance(result[0], OSError):
        raise result[0]
    addresses = result[0]
    if not addresses or len(addresses) > 64:
        raise ValueError("Invalid DNS response")
    for family, _, _, _, addr in addresses:
        ip = ipaddress.ip_address(addr[0])
        if (family not in (socket.AF_INET, socket.AF_INET6) or not ip.is_global
                or ip.is_multicast or ip.is_reserved or getattr(ip, "ipv4_mapped", None)
                or getattr(ip, "sixtofour", None) or getattr(ip, "teredo", None)
                or any(ip in net for net in _TRANSLATION_NETS)):
            raise ValueError("DNS resolved to a non-public address")
    return addresses


def _clean(value: str) -> str:
    value = "".join(c for c in value if c in "\n\t" or (c.isprintable() and c != "\x1b"))
    return SensitiveDataScanner.scan_and_redact(value).clean_text
