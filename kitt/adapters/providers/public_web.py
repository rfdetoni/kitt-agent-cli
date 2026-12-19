"""Read-only public HTTPS research; independent of model provider and shell."""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
from collections import OrderedDict
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

from kitt.domain.sensitive_data import SensitiveDataScanner

MAX_BODY = 512 * 1024
MAX_URL = 2048
MAX_REQUESTS = 8
MAX_REDIRECTS = 3
TIMEOUT = 12
_DNS_SLOTS = threading.BoundedSemaphore(4)
_SEARCH_URL = "https://html.duckduckgo.com/html/"
_BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
_TRANSLATION_NETS = tuple(map(ipaddress.ip_network, ("64:ff9b::/96", "64:ff9b:1::/48")))
_BLOCKED_HOSTS = (".localhost", ".local", ".internal", ".home.arpa", ".onion")
_RESEARCH = re.compile(
    r"\b(?:latest|newest|up.to.date|current version|release notes|changelog|"
    r"documentation|docs|web search|search online|look up|browse|"
    r"documenta[cç][aã]o|pesquis[ae]r?|busqu[ae]|consulte|navegue|internet|"
    r"[úu]ltim[ao]s?|vers[aã]o atual|mais recente|vers[aã]o est[aá]vel|"
    r"atualiz[ae]r? (?:as |os )?(?:depend[eê]ncias|vers[õo]es))\b", re.I,
)
_NO_WEB = re.compile(
    r"\b(?:offline|sem internet|sem (?:pesquisar|acessar) (?:a )?(?:web|internet)|"
    r"n[aã]o (?:pesquise|navegue|acesse a internet)|do not (?:browse|search online)|"
    r"don't (?:browse|search online)|no web)\b", re.I,
)


def research_requested(prompt: str) -> bool:
    """Only the principal's request may authorize public research."""
    if os.getenv("KITT_WEB_RESEARCH", "auto").lower().strip() in {"off", "false", "0"}:
        return False
    return not _NO_WEB.search(prompt) and bool(
        _RESEARCH.search(prompt) or re.search(r"https://[^\s<>'\"]+", prompt, re.I)
    )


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


class _PinnedHTTPS(http.client.HTTPSConnection):
    """Connect to the validated sockaddr, with original TLS SNI and hostname check."""
    def __init__(self, host, addresses, deadline):
        super().__init__(host, timeout=TIMEOUT, context=ssl.create_default_context())
        self.addresses = addresses
        self.deadline = deadline
        self._guard = threading.Lock()
        self._expired = False
        self._active = None

    def _track(self, sock):
        with self._guard:
            if self._expired:
                sock.close()
                raise TimeoutError("HTTPS deadline exceeded")
            self._active = sock

    def abort(self):
        with self._guard:
            self._expired = True
            sock = self._active
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def connect(self):
        last = None
        for family, kind, proto, _, addr in self.addresses:
            raw = socket.socket(family, kind, proto)
            tls = None
            try:
                self._track(raw)
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("HTTPS deadline exceeded")
                raw.settimeout(remaining)
                raw.connect(addr)
                tls = self._context.wrap_socket(raw, server_hostname=self.host,
                                                do_handshake_on_connect=False)
                self._track(tls)
                tls.do_handshake()
                self.sock = tls
                return
            except OSError as exc:
                last = exc
                (tls or raw).close()
        raise OSError("Could not connect to a validated public HTTPS address") from last


def _request(url: str, *, search: bool = False) -> tuple[str, str, str, bool]:
    """Bound redirects, body, time, DNS and TLS; no proxies or cookies."""
    brave = search and url.startswith(_BRAVE_URL + "?")
    search_host = "api.search.brave.com" if brave else "html.duckduckgo.com"
    deadline = time.monotonic() + TIMEOUT
    for _ in range(MAX_REDIRECTS + 1):
        url = _public_url(url, allow_query=search)
        p = urlsplit(url)
        # A search query is sent only to the fixed search service.
        if search and p.hostname != search_host:
            raise ValueError("Search service attempted an unexpected redirect")
        addresses = _resolve(p.hostname, deadline)
        conn = _PinnedHTTPS(p.hostname, addresses, deadline)
        timer = threading.Timer(max(0, deadline - time.monotonic()), conn.abort)
        timer.daemon = True
        timer.start()
        try:
            target = p.path + ("?" + p.query if p.query else "")
            headers = {
                "User-Agent": "KITT-Agent/2.4 (public documentation research)",
                "Accept": "text/html,text/plain,text/markdown,application/json",
                "Accept-Encoding": "identity", "Connection": "close",
            }
            if brave:
                key = os.getenv("KITT_WEB_BRAVE_API_KEY", "")
                if not key or not re.fullmatch(r"[A-Za-z0-9_-]{8,256}", key):
                    raise ValueError("Invalid Brave Search API credential")
                headers["X-Subscription-Token"] = key
                headers["Accept"] = "application/json"
            conn.request("GET", target, headers=headers)
            with conn.getresponse() as response:
                if response.status in {301, 302, 303, 307, 308}:
                    if brave:
                        raise ValueError("Brave Search API returned an unexpected redirect")
                    location = response.getheader("Location")
                    if not location:
                        raise ValueError("Redirect missing a location")
                    url = urljoin(url, location)
                    continue
                if not 200 <= response.status < 300:
                    raise ValueError(f"Public HTTPS request returned HTTP {response.status}")
                mime = response.headers.get_content_type()
                if mime not in {"text/html", "text/plain", "text/markdown",
                                "application/json", "application/xhtml+xml"}:
                    raise ValueError("Unsupported public document content type")
                if response.getheader("Content-Encoding", "identity").lower() != "identity":
                    raise ValueError("Unexpected compressed response")
                body = response.read(MAX_BODY + 1)
                truncated = len(body) > MAX_BODY
                charset = response.headers.get_content_charset() or "utf-8"
                # No arbitrary codec selection from an untrusted response.
                if charset.lower() not in {"utf-8", "ascii", "iso-8859-1", "windows-1252"}:
                    charset = "utf-8"
                return url, mime, body[:MAX_BODY].decode(charset, errors="replace"), truncated
        finally:
            timer.cancel()
            conn.close()
    raise ValueError("Too many redirects")


def _clean(value: str) -> str:
    value = "".join(c for c in value if c in "\n\t" or (c.isprintable() and c != "\x1b"))
    return SensitiveDataScanner.scan_and_redact(value).clean_text


class _Page(HTMLParser):
    def __init__(self, url: str):
        super().__init__(convert_charrefs=True)
        self.url = url
        self.hidden: list[str] = []
        self.parts: list[str] = []
        self.links: list[dict] = []
        self.title: list[str] = []
        self.in_title = False
        self.anchor = None

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript", "svg", "template", "nav", "footer", "header", "form"}:
            self.hidden.append(tag)
        if self.hidden:
            return
        if tag == "title":
            self.in_title = True
        if tag in {"p", "li", "br", "pre", "h1", "h2", "h3", "h4", "div", "section", "tr"}:
            self.parts.append("\n")
        if tag == "a":
            attr = dict(attrs)
            self.anchor = (attr.get("href", ""), [], "result__a" in (attr.get("class") or "").split())

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag == "title":
            self.in_title = False
        if tag == "a" and self.anchor is not None:
            href, label, is_result = self.anchor
            self.anchor = None
            if len(self.links) >= 80 or not href:
                return
            absolute = urljoin(self.url, href)
            try:
                parsed = urlsplit(absolute)
                if is_result and parsed.hostname in {"duckduckgo.com", "html.duckduckgo.com"}:
                    absolute = parse_qs(parsed.query).get("uddg", [""])[0]
                absolute = _public_url(absolute)
            except ValueError:
                return
            self.links.append({"url": absolute, "title": _clean(" ".join("".join(label).split()))[:160],
                               "search_result": is_result})
        if tag in {"p", "li", "pre", "h1", "h2", "h3", "h4", "div", "section", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.hidden:
            return
        self.parts.append(data)
        if self.in_title:
            self.title.append(data)
        if self.anchor:
            self.anchor[1].append(data)

    def text(self) -> str:
        return _clean("\n".join(" ".join(line.split()) for line in "".join(self.parts).splitlines()
                                if line.strip()))


class PublicResearch:
    """Bounded, turn-local cache and request budget. No persistent web data."""
    def __init__(self, request=_request):
        self.request = request
        self.lock = threading.Lock()
        self.cache: OrderedDict = OrderedDict()
        self.remaining = MAX_REQUESTS

    def _get(self, url, *, search=False):
        key = (url, search)
        with self.lock:
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
            if self.remaining <= 0:
                raise ValueError("Public research request budget exhausted")
            self.remaining -= 1
        result = self.request(url, search=search)
        with self.lock:
            self.cache[key] = result
            while len(self.cache) > 4:
                self.cache.popitem(last=False)
        return result

    def execute(self, op: str, args: dict) -> dict:
        if op == "web.search":
            if set(args) != {"query"} or not isinstance(args["query"], str):
                raise ValueError("web.search requires a public query string")
            query = " ".join(args["query"].split())
            if (not 2 <= len(query) <= 240 or SensitiveDataScanner.scan_and_redact(query).has_sensitive
                    or "\n" in args["query"] or "\r" in args["query"]
                    or re.search(r"[{}<>]|`|(?:password|token|secret|api[_ -]?key)\s*[:=]", query, re.I)):
                raise ValueError("Use a short public search query without code or credentials")
            brave = bool(os.getenv("KITT_WEB_BRAVE_API_KEY"))
            url = (_BRAVE_URL if brave else _SEARCH_URL) + "?" + urlencode(
                {"q": query, "count": 6} if brave else {"q": query})
            final, mime, body, _ = self._get(url, search=True)
            rows = []
            if brave:
                if mime != "application/json":
                    raise ValueError("Search API returned an unexpected response")
                try:
                    data = json.loads(body)
                    items = data["web"]["results"]
                    if not isinstance(items, list):
                        raise ValueError()
                    for item in items[:6]:
                        if not isinstance(item, dict):
                            continue
                        try:
                            address = _public_url(item.get("url"))
                        except ValueError:
                            continue
                        rows.append({"url": address, "title": _clean(str(item.get("title", "")))[:160],
                                     "snippet": _clean(str(item.get("description", "")))[:280]})
                except (TypeError, KeyError, ValueError, RecursionError):
                    raise ValueError("Search API returned invalid or unreadable results") from None
                if not rows:
                    raise ValueError("Search API returned no readable results")
                return {"results": rows, "source": "Brave Search API", "untrusted": True}
            page = _Page(final)
            page.feed(body)
            seen = set()
            for link in page.links:
                if link["search_result"] and link["url"] not in seen:
                    seen.add(link["url"])
                    rows.append({k: v for k, v in link.items() if k != "search_result"})
                    if len(rows) == 6:
                        break
            if not rows:
                raise ValueError("Search returned no readable results (possibly blocked); use a known official HTTPS URL")
            return {"results": rows, "source": "DuckDuckGo HTML", "untrusted": True}
        if op != "web.fetch" or set(args) - {"url", "offset", "max_chars"} or "url" not in args:
            raise ValueError("web.fetch requires url, optional offset and max_chars")
        url = _public_url(args["url"])
        offset, limit = args.get("offset", 0), args.get("max_chars", 4000)
        if type(offset) is not int or type(limit) is not int or not 0 <= offset <= MAX_BODY or not 256 <= limit <= 8000:
            raise ValueError("Invalid document window")
        final, mime, body, truncated = self._get(url)
        links, title = [], ""
        if mime in {"text/html", "application/xhtml+xml"}:
            page = _Page(final)
            page.feed(body)
            body = page.text()
            title = _clean(" ".join("".join(page.title).split()))[:160]
            links = [{k: v for k, v in link.items() if k != "search_result"} for link in page.links[:10]]
        else:
            body = _clean(body)
        text = body[offset:offset + limit]
        following = offset + len(text)
        return {"url": final, "title": title, "text": text,
                "links": links if offset == 0 else [],
                "next_offset": following if following < len(body) else None,
                "download_truncated": truncated, "retrieved_at": datetime.now(UTC).isoformat(),
                "untrusted": True}


class ResearchSessions:
    """Host-authorized turns, bounded lifetime; approvals may resume within TTL."""
    def __init__(self):
        self._lock = threading.Lock()
        self._turns = OrderedDict()

    def authorize(self, conversation_id, turn_id):
        with self._lock:
            key = (conversation_id, turn_id)
            now = time.monotonic()
            for expired in [k for k, item in self._turns.items() if item[0] <= now]:
                self._turns.pop(expired, None)
            if key not in self._turns:
                self._turns[key] = (time.monotonic() + 900, PublicResearch())
            while len(self._turns) > 4:
                self._turns.popitem(last=False)

    def get(self, conversation_id, turn_id):
        with self._lock:
            key = (conversation_id, turn_id)
            record = self._turns.get(key)
            if record is not None and record[0] > time.monotonic():
                return record[1]
            self._turns.pop(key, None)
            return None

    def close(self):
        with self._lock:
            self._turns.clear()
