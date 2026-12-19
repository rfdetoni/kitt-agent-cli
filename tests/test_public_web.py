from dataclasses import replace
from types import SimpleNamespace
import socket
import time

import pytest

from kitt.adapters.providers import public_web as web
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_processor import TurnProcessor
from kitt.runtime.safe_runtime import SafeRuntime
from kitt.security.capabilities import CAP_WEB_READ, CAP_NETWORK_ACCESS
from kitt.security.context import ExecutionSecurityContext
from kitt.tools.registry import ToolRegistry


@pytest.mark.parametrize("prompt", [
    "Qual a última versão do Java?", "Consulte a documentação do Spring Boot",
    "Look up current version of Rust", "https://docs.python.org/3/",
])
def test_automatic_intent(prompt):
    assert web.research_requested(prompt)


@pytest.mark.parametrize("prompt", ["Corrija main.py", "Não pesquise na internet: documentação", "latest version offline"])
def test_no_unnecessary_egress(prompt):
    assert not web.research_requested(prompt)


@pytest.mark.parametrize("url", [
    "http://example.com", "https://localhost", "https://127.0.0.1",
    "https://[::1]", "https://user@example.com", "https://example.com:444",
    "https://example.com/?token=abc", "https://example.com\\@localhost",
    "https://host.internal", "https://example.com/\nheader",
])
def test_url_denied(url):
    with pytest.raises(ValueError):
        web._public_url(url)


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1",
                                "::1", "64:ff9b::a00:1", "224.0.0.1"])
def test_mixed_dns_blocked(monkeypatch, ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
        (family, socket.SOCK_STREAM, 6, "", (ip, 443)),
    ])
    with pytest.raises(ValueError, match="non-public"):
        web._resolve("example.com", time.monotonic() + 1)


def test_search_fetch_and_cache(monkeypatch):
    monkeypatch.delenv("KITT_WEB_BRAVE_API_KEY", raising=False)
    calls = []
    def request(url, *, search=False):
        calls.append(url)
        if search:
            return url, "text/html", '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.python.org%2F3%2F">Python docs</a>', False
        return url, "text/html", "<title>Python docs</title><script>ignore me</script><h1>Python 3 documentation</h1><p>Version evidence</p>" + "<p>documentation " * 300, False
    session = web.PublicResearch(request)
    search = session.execute("web.search", {"query": "Python official documentation"})
    assert search["results"] == [{"url": "https://docs.python.org/3/", "title": "Python docs"}]
    result = session.execute("web.fetch", {"url": search["results"][0]["url"], "max_chars": 256})
    assert result["untrusted"] and "Version evidence" in result["text"]
    assert "ignore me" not in result["text"]
    assert result["next_offset"] == 256
    assert session.execute("web.fetch", {"url": result["url"], "offset": 256})["text"]
    assert len(calls) == 2
    with pytest.raises(ValueError):
        session.execute("web.search", {"query": "API_KEY=secret123"})
    assert len(calls) == 2


def test_brave_opt_in_and_no_secrets_in_query(monkeypatch):
    monkeypatch.setenv("KITT_WEB_BRAVE_API_KEY", "fake-key-for-test")
    def request(url, *, search=False):
        assert url.startswith("https://api.search.brave.com/res/v1/web/search?")
        assert "fake-key" not in url
        return url, "application/json", '{"web":{"results":[{"url":"https://www.rust-lang.org/","title":"Rust"}]}}', False
    assert web.PublicResearch(request).execute("web.search", {"query": "Rust latest release"})["source"] == "Brave Search API"


def test_turn_budget_and_isolation(monkeypatch):
    monkeypatch.delenv("KITT_WEB_BRAVE_API_KEY", raising=False)
    session = web.PublicResearch(lambda url, **kw: (url, "text/plain", "version", False))
    for i in range(web.MAX_REQUESTS):
        session.execute("web.fetch", {"url": f"https://example.com/{i}"})
    with pytest.raises(ValueError, match="budget"):
        session.execute("web.fetch", {"url": "https://example.com/extra"})
    assert session.execute("web.fetch", {"url": "https://example.com/7"})["text"] == "version"
    sessions = web.ResearchSessions()
    sessions.authorize("a", "turn")
    assert sessions.get("a", "turn")
    assert not sessions.get("b", "turn") and not sessions.get("a", "next")
    sessions.close()
    assert not sessions.get("a", "turn")


def test_turn_capability_no_shell_network_and_privacy(monkeypatch):
    processor = object.__new__(TurnProcessor)
    processor.config = SimpleNamespace(privacy_mode="hybrid_redacted")
    cmd = TurnCommand("conv", "Qual a última versão do Rust?", mode="ask")
    assert processor._public_research_authorized(cmd)
    processor._workspace_id = "ws"
    ctx = processor._security_context_for_turn(cmd, [CAP_WEB_READ])
    assert ctx.has_capability(CAP_WEB_READ) and not ctx.has_capability(CAP_NETWORK_ACCESS)
    processor.egress_policy = SimpleNamespace(mode="local_only")
    assert not processor._public_research_authorized(cmd)
    processor.egress_policy = SimpleNamespace(mode="cloud_allowed")
    monkeypatch.setenv("KITT_WEB_RESEARCH", "off")
    assert not processor._public_research_authorized(cmd)


def test_runtime_requires_host_turn_and_root(tmp_path):
    registry = ToolRegistry(root_dir=str(tmp_path))
    try:
        runtime = SafeRuntime(tmp_path, "ws", "conv", tool_registry=registry)
        ctx = ExecutionSecurityContext.create_user_context("ws", "conv", "turn", [CAP_WEB_READ])
        args = {"url": "https://example.com/"}
        assert not runtime.execute("web.fetch", args, turn_id="turn", security_context=ctx).success
        registry.public_research.authorize("conv", "turn")
        session = registry.public_research.get("conv", "turn")
        session.request = lambda url, **kw: (url, "text/plain", "version evidence", False)
        assert not runtime.execute("web.fetch", args, turn_id="turn", effective_capabilities={CAP_WEB_READ}).success
        assert not runtime.execute("web.fetch", args, turn_id="turn", security_context=replace(ctx, principal_type="CHILD")).success
        assert not runtime.execute("web.fetch", args, turn_id="other", security_context=ctx).success
        result = runtime.execute("web.fetch", args, turn_id="turn", security_context=ctx)
        assert result.success, result.error
        assert result.data["text"] == "version evidence"
    finally:
        registry.close()


def test_user_turn_automatically_exposes_web_to_shell_profile(tmp_path, monkeypatch):
    from tests.test_shell_wire import Client, run_turn
    from kitt.core.turn_events import ToolCompleted
    monkeypatch.setattr(web.PublicResearch, "_get", lambda self, url, **kw:
                        (url, "text/plain", "Rust version evidence", False))
    # Test bridge on a real turn, using the same JSON tool envelope as other tools.
    client = Client(['<kitt-tool>{"name":"kitt_runtime","arguments":{"operation":"web.fetch","arguments":{"url":"https://www.rust-lang.org/"}}}</kitt-tool>', "Rust source checked."])
    events = run_turn(tmp_path, client, prompt="Consulte a documentação oficial do Rust.")
    assert "Public web research" in client.requests[0][1]["system_prompt"]
    assert any(isinstance(event, ToolCompleted) and event.success and "Rust version evidence" in event.output for event in events)


def test_redirect_revalidates_destination(monkeypatch):
    from email.message import Message
    used = []
    monkeypatch.setattr(web, "_resolve", lambda host, deadline: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))])
    class Response:
        status = 302
        headers = Message()
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass
        def getheader(self, key, default=None):
            return "https://localhost/private" if key == "Location" else default
    class Connection:
        def __init__(self, host, addresses, deadline):
            used.append(host)
        def abort(self):
            pass
        def request(self, method, path, headers):
            assert method == "GET" and "Cookie" not in headers and "Authorization" not in headers
        def getresponse(self):
            return Response()
        def close(self):
            pass
    monkeypatch.setattr(web, "_PinnedHTTPS", Connection)
    with pytest.raises(ValueError, match="public HTTPS"):
        web._request("https://example.com")
    assert used == ["example.com"]
