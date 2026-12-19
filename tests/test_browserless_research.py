from types import SimpleNamespace
import json
import pytest

from kitt.adapters.providers import browserless_bap as bap
from kitt.adapters.providers import public_web as web


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("KITT_BROWSERLESS", "auto")
    monkeypatch.setenv("KITT_BROWSERLESS_ISOLATED", "1")
    monkeypatch.setenv("KITT_BROWSERLESS_TOKEN", "operator-secret-token")
    monkeypatch.setenv("KITT_BROWSERLESS_ENDPOINT", "ws://127.0.0.1:3000/chromium/bql")
    return bap.BrowserlessConfig.from_env()


def test_config_opt_in(monkeypatch):
    monkeypatch.delenv("KITT_BROWSERLESS", raising=False)
    assert bap.BrowserlessConfig.from_env() is None
    monkeypatch.setenv("KITT_BROWSERLESS", "auto")
    monkeypatch.delenv("KITT_BROWSERLESS_ISOLATED", raising=False)
    with pytest.raises(ValueError, match="operator"):
        bap.BrowserlessConfig.from_env()


@pytest.mark.parametrize("url", [
    "ws://192.168.1.5:3000/chromium/bql",
    "wss://browser.example.com/chromium/bql?token=leak",
    "wss://user:pass@browser.example.com/chromium/bql",
    "wss://browser.example.com/function",
])
def test_endpoint_rejected(configured, monkeypatch, url):
    monkeypatch.setenv("KITT_BROWSERLESS_ENDPOINT", url)
    with pytest.raises(ValueError):
        bap.BrowserlessConfig.from_env()


def test_http_first_render_and_cache(configured, monkeypatch):
    calls = []
    def request(url, **kw):
        calls.append("http")
        return url, "text/html", '<html><script src="app.js"></script><div id="root"></div></html>', False
    def render(url, config):
        calls.append("browser")
        return url, "text/markdown", "# Actual documentation\n" + "a" * 400, False
    monkeypatch.setattr(bap, "fetch", render)
    session = web.PublicResearch(request)
    result = session.execute("web.fetch", {"url": "https://docs.example.com/", "max_chars": 256})
    assert result["backend"] == "browserless-bap"
    assert "Actual documentation" in result["text"]
    session.execute("web.fetch", {"url": "https://docs.example.com/", "offset": 256})
    assert calls == ["http", "browser"]


def test_static_http_and_denials_never_trigger_browser(configured, monkeypatch):
    monkeypatch.setattr(bap, "fetch", lambda *a: pytest.fail("unexpected remote browser"))
    session = web.PublicResearch(lambda url, **kw: (url,"text/html","<main>real documentation</main>",False))
    assert session.execute("web.fetch", {"url": "https://docs.example.com/"})["backend"] == "http"
    def denied(*a, **kw):
        raise ValueError("Public HTTPS request returned HTTP 403")
    with pytest.raises(ValueError, match="403"):
        web.PublicResearch(denied).execute("web.fetch", {"url":"https://docs.example.com/"})
    with pytest.raises(ValueError):
        session.execute("web.fetch", {"url":"https://localhost", "render":"browser"})


def test_actual_sdk_protocol_and_cleanup(configured, monkeypatch):
    """Use installed SDK 0.5.1 and its supported transport injection, not a fake API."""
    sdk = pytest.importorskip("browserless_bap.sync_api")
    sent, closed = [], []
    monkeypatch.setattr(bap, "_resolve", lambda host, deadline: [("public",)])
    class Transport:
        def bind(self, handlers):
            self.handlers = handlers
        async def send(self, message):
            frame = json.loads(message)
            sent.append(frame)
            if frame["type"] == "connection_init":
                self.handlers.on_message(json.dumps({"type":"connection_ack"}))
            elif frame["type"] == "subscribe":
                query = frame["payload"]["query"]
                if "reject(" in query:
                    data = {"reject":{"time":1}}
                elif "goto(" in query:
                    data = {"goto":{"status":200,"url":"https://example.com/","ip":"8.8.8.8","time":1}}
                elif "markdown(" in query:
                    data = {"markdown":{"markdown":"# Documentation\noperator-secret-token","time":1}}
                elif "url" in query:
                    data = {"url":{"url":"https://example.com/","time":1}}
                else:
                    pytest.fail(query)
                self.handlers.on_message(json.dumps({"type":"next","id":frame["id"],"payload":{"data":data}}))
                self.handlers.on_message(json.dumps({"type":"complete","id":frame["id"]}))
        async def close(self):
            closed.append(True)
    original = sdk.Browserless.connect
    def connect(**kwargs):
        assert kwargs["max_message_size"] == bap.MAX_MESSAGE_BYTES
        assert kwargs["connect_timeout"] == 3000
        return original(**kwargs, transport=lambda url: Transport())
    result = bap.fetch("https://example.com/", configured,
                       sdk=SimpleNamespace(Browserless=SimpleNamespace(connect=connect)))
    assert result[2] == "# Documentation\n[REDACTED]"
    assert closed
    assert len([f for f in sent if f["type"] == "subscribe"]) == 4


def test_browser_error_does_not_leak_credentials(configured, monkeypatch):
    monkeypatch.setattr(bap, "_resolve", lambda *args: [])
    def connect(**kw):
        raise RuntimeError("wss://example.com?token=operator-secret-token")
    with pytest.raises(ValueError) as exc:
        bap.fetch("https://example.com/", configured,
                  sdk=SimpleNamespace(Browserless=SimpleNamespace(connect=connect)))
    assert configured.token not in str(exc.value)


def test_mdns_candidates_not_trusted(monkeypatch):
    import zeroconf
    events = []
    class Z:
        def get_service_info(self, service, name, timeout):
            assert service == "_browserless._tcp.local." and timeout <= 250
            return SimpleNamespace(server="browser.local.", port=3000)
        def close(self):
            events.append("close")
    class B:
        def __init__(self, zc, service, listener):
            listener.add_service(zc, service, "browser._browserless._tcp.local.")
        def cancel(self):
            events.append("cancel")
    monkeypatch.setattr(zeroconf, "Zeroconf", Z)
    monkeypatch.setattr(zeroconf, "ServiceBrowser", B)
    assert bap.discover(wait_seconds=0) == [
        {"endpoint":"wss://browser.local:3000/chromium/bql","trusted":False}]
    assert events == ["cancel", "close"]
