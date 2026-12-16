from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from kitt.adapters.providers.backends.anthropic import AnthropicAdapter
from kitt.adapters.providers.backends.gemini import GeminiAdapter
from kitt.adapters.providers.http_security import (
    RedirectBlockedError,
    TransportCancellation,
    TransportCancelled,
    _HTTP_POOL,
    cancellation_scope,
    secure_urlopen,
)
from kitt.adapters.providers.tool_messages import (
    anthropic_tools_from_definitions,
    gemini_tools_from_definitions,
    normalize_anthropic_messages,
    normalize_gemini_contents,
)
from kitt.core.execution_request import ExecutionRequest
from kitt.core.turn_tool_helpers import _dedup_read_output, _invalidate_seen_reads
from kitt.domain.local_model import native_tools_supported
from kitt.domain.providers import LLMRequest, ProviderContextOverflowError
from kitt.domain.tokens import TokenCounter
from kitt.history.context_builder import HistoryContextBuilder
from kitt.history.database import HistoryDatabase
from kitt.history.repository import HistoryRepository
from kitt.history.session_tree import SessionTreeRepository


def _sse_response(lines: list[bytes]) -> io.BytesIO:
    return io.BytesIO(b"".join(lines))


def test_native_tools_supported_for_anthropic_and_gemini():
    assert native_tools_supported(SimpleNamespace(backend="anthropic", protocol="anthropic-messages"))
    assert native_tools_supported(SimpleNamespace(backend="gemini", protocol="gemini-native"))


def test_anthropic_prompt_cache_native_tools_and_usage():
    usage_events: list[dict] = []
    captured: dict = {}

    def fake_urlopen(req, timeout=10.0):
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        return _sse_response([
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":100,"cache_creation_input_tokens":50,"cache_read_input_tokens":400}}}\n',
            b'data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_1","name":"read_file","input":{}}}\n',
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\\"path\\":\\"a.py\\"}"}}\n',
            b'data: {"type":"content_block_stop","index":0}\n',
            b'data: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"toolu_2","name":"read_file","input":{"path":"b.py"}}}\n',
            b'data: {"type":"content_block_stop","index":1}\n',
            b'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":25}}\n',
            b'data: {"type":"message_stop"}\n',
        ])

    tools = [{"name": "read_file", "description": "Read a file", "args": {"path": "str"}}]
    bridge_msg = (
        '<kitt-tool>{"id":"call_0","name":"read_file","arguments":{"path":"x.py"}}</kitt-tool>'
    )
    req = LLMRequest(
        model="claude-sonnet-4-5",
        system_prompt="System rules",
        messages=[
            {"role": "user", "content": "Read x.py"},
            {"role": "assistant", "content": bridge_msg},
            {"role": "user", "content": "[HOST]\nread_file result from the host.\nstatus=success\nhello"},
        ],
        tool_definitions=tools,
        base_url="https://api.anthropic.com",
        api_key="test-key",
        usage_callback=usage_events.append,
    )

    with patch("kitt.adapters.providers.backends.anthropic.secure_urlopen", side_effect=fake_urlopen):
        chunks = list(AnthropicAdapter().stream(req))

    joined = "".join(chunks)
    assert "<kitt-tool>" in joined
    assert '"id": "toolu_1"' in joined and '"path": "a.py"' in joined
    assert '"id": "toolu_2"' in joined and '"path": "b.py"' in joined

    payload = captured["payload"]
    assert payload["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert payload["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert payload["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert payload["messages"][1]["content"][0]["type"] == "tool_use"
    assert payload["messages"][2]["content"][0]["type"] == "tool_result"

    assert usage_events == [{
        "prompt_tokens": 550,
        "completion_tokens": 25,
        "prompt_tokens_details": {"cached_tokens": 400},
    }]


def test_anthropic_message_normalization_merges_same_role():
    msgs = normalize_anthropic_messages([
        {"role": "system", "content": "ignored"},
        {"role": "user", "content": "part 1"},
        {"role": "user", "content": "part 2"},
        {"role": "assistant", "content": "<think>secret</think>answer"},
    ])
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user"
    assert [b["text"] for b in msgs[0]["content"]] == ["part 1", "part 2"]
    assert msgs[1] == {"role": "assistant", "content": "answer"}
    assert anthropic_tools_from_definitions([]) == []


def test_gemini_native_tools_usage_and_overflow():
    usage_events: list[dict] = []
    captured: dict = {}

    def fake_urlopen(req, timeout=10.0):
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        return _sse_response([
            b'data: {"candidates":[{"content":{"parts":[{"functionCall":{"name":"read_file","args":{"path":"a.py"}}},{"functionCall":{"name":"read_file","args":{"path":"b.py"}}}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":120,"candidatesTokenCount":18,"cachedContentTokenCount":80}}\n',
        ])

    tools = [{"name": "read_file", "description": "Read", "args": {"path": "str"}}]
    gtools = gemini_tools_from_definitions(tools)
    assert "additionalProperties" not in json.dumps(gtools)
    gcontents = normalize_gemini_contents([
        {"role": "assistant", "content": '<kitt-tool>{"id":"c1","name":"read_file","arguments":{"path":"x.py"}}</kitt-tool>'},
        {"role": "user", "content": "[HOST]\nread_file result from the host.\nstatus=success\nok"},
    ])
    assert gcontents[0]["role"] == "model" and "functionCall" in gcontents[0]["parts"][0]
    assert gcontents[1]["role"] == "user" and "functionResponse" in gcontents[1]["parts"][0]

    req = LLMRequest(
        model="gemini-2.5-flash",
        system_prompt="System rules",
        messages=[{"role": "user", "content": "Read a.py and b.py"}],
        tool_definitions=tools,
        base_url="https://generativelanguage.googleapis.com",
        api_key="test-key",
        usage_callback=usage_events.append,
    )
    with patch("kitt.adapters.providers.backends.gemini.secure_urlopen", side_effect=fake_urlopen):
        chunks = list(GeminiAdapter().stream(req))

    joined = "".join(chunks)
    assert "gemini_call_1" in joined and "gemini_call_2" in joined
    assert "tools" in captured["payload"]
    assert usage_events == [{
        "prompt_tokens": 120,
        "completion_tokens": 18,
        "prompt_tokens_details": {"cached_tokens": 80},
    }]

    overflow_req = LLMRequest(model="gemini-2.5-flash", messages=[{"role": "user", "content": "hi"}])
    with patch(
        "kitt.adapters.providers.backends.gemini.secure_urlopen",
        return_value=_sse_response([b'data: {"error":{"status":"INVALID_ARGUMENT","message":"maximum context length exceeded"}}\n']),
    ):
        with pytest.raises(ProviderContextOverflowError):
            list(GeminiAdapter().stream(overflow_req))


def test_session_tree_get_active_path_single_query_and_invariants():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        db = HistoryDatabase(tmp)
        repo = HistoryRepository(db)
        tree = SessionTreeRepository(db)
        ws = repo.get_or_create_workspace(tmp)
        conv = repo.create_conversation(ws["id"], "tree-test")
        conv_other = repo.create_conversation(ws["id"], "other")

        ids = []
        for idx in range(15):
            e = tree.append_entry(conv["id"], "MESSAGE", {"role": "user", "content": f"msg-{idx}"})
            ids.append(e.id)

        select_count = 0
        orig_get_conn = db.get_connection

        class CountingConn:
            def __init__(self, ctx):
                self._ctx = ctx
                self._conn = None

            def __enter__(self):
                self._conn = self._ctx.__enter__()
                self._conn.set_trace_callback(self._trace)
                return self._conn

            def __exit__(self, *args):
                self._conn.set_trace_callback(None)
                return self._ctx.__exit__(*args)

            @staticmethod
            def _trace(sql: str):
                nonlocal select_count
                if "SELECT" in sql.upper():
                    select_count += 1

        with patch.object(db, "get_connection", side_effect=lambda: CountingConn(orig_get_conn())):
            path = tree.get_active_path(conv["id"])

        assert [e.id for e in path] == ids
        assert select_count == 1

        with pytest.raises(ValueError, match="Cycle or excessive depth"):
            tree.get_active_path(conv["id"], max_depth=5)

        # Cross-conversation parent check
        other_entry = tree.append_entry(conv_other["id"], "MESSAGE", {"role": "user", "content": "other"})
        with db.get_connection() as conn:
            conn.execute("UPDATE session_entries SET parent_entry_id = ? WHERE id = ?", (other_entry.id, ids[0]))
        with pytest.raises(ValueError, match="Cross-conversation"):
            tree.get_active_path(conv["id"])

        # Cycle check
        with db.get_connection() as conn:
            conn.execute("UPDATE session_entries SET parent_entry_id = ? WHERE id = ?", (ids[-1], ids[0]))
        with pytest.raises(ValueError, match="Cycle or excessive depth"):
            tree.get_active_path(conv["id"])


def test_history_context_builder_incremental_budget():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        db = HistoryDatabase(tmp)
        repo = HistoryRepository(db)
        tree = SessionTreeRepository(db)
        ws = repo.get_or_create_workspace(tmp)
        conv = repo.create_conversation(ws["id"], "ctx-builder")
        for i in range(10):
            tree.append_entry(conv["id"], "MESSAGE", {"role": "user", "content": f"item {i} " + ("word " * 15)})
        built = HistoryContextBuilder(tree).build(conv["id"], max_tokens=60)
        assert built
        assert TokenCounter.count_tokens(built) <= 65


def test_http_security_keepalive_pool_reuse_and_safety():
    _HTTP_POOL.close_all()
    client_ports: list[int] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            client_ports.append(self.client_address[1])
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/err":
                body = b"bad"
                self.send_response(500)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = b"ok-body"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with secure_urlopen(f"{base}/ok1", timeout=5) as r1:
            assert r1.read() == b"ok-body"
        with secure_urlopen(f"{base}/ok2", timeout=5) as r2:
            assert r2.read() == b"ok-body"
        assert len(client_ports) == 2
        assert client_ports[0] == client_ports[1]

        # Closing without draining must NOT reuse the connection.
        with secure_urlopen(f"{base}/partial", timeout=5) as r3:
            _ = r3.read(2)
        with secure_urlopen(f"{base}/ok3", timeout=5) as r4:
            assert r4.read() == b"ok-body"
        assert client_ports[3] != client_ports[2]

        # Redirect still blocked.
        with pytest.raises(RedirectBlockedError):
            secure_urlopen(f"{base}/redirect", timeout=5)

        # Cancelled connection does not return to pool.
        token = TransportCancellation()
        token.cancel()
        with pytest.raises(TransportCancelled):
            with cancellation_scope(token):
                secure_urlopen(f"{base}/ok4", timeout=5)
    finally:
        _HTTP_POOL.close_all()
        server.shutdown()
        server.server_close()


def test_execution_request_cache_and_read_dedup():
    defs = [{"name": "read_file", "args": {"path": "str"}}]
    req = ExecutionRequest(system_prompt="s", messages=[], enabled_tools=["read_file"], tool_definitions=defs)
    with patch("kitt.core.execution_request.json.dumps", wraps=json.dumps) as dumps_spy:
        s1 = req.serialized_tool_definitions()
        s2 = req.serialized_tool_definitions()
        assert s1 == s2
        assert dumps_spy.call_count == 1

    seen: dict = {}
    meta = {
        "output_family": "read",
        "hash_scope": "returned_range",
        "path": "src/app.py",
        "start_line": 1,
        "end_line": 20,
        "full_file_hash": "abc123def4567890",
    }
    long_text = "x" * 350
    first = _dedup_read_output("read_file", {"path": "src/app.py"}, meta, long_text, 1, seen)
    assert first == long_text
    second = _dedup_read_output("read_file", {"path": "src/app.py"}, meta, long_text, 2, seen)
    assert "unchanged since round 1" in second
    assert "abc123def456" in second

    # Hash change bypasses dedup and updates cache.
    meta_changed = {**meta, "full_file_hash": "9998887776665554"}
    third = _dedup_read_output("read_file", {"path": "src/app.py"}, meta_changed, long_text, 3, seen)
    assert third == long_text

    # Path invalidation clears cached read.
    _invalidate_seen_reads(seen, ["src/app.py"])
    assert seen == {}
