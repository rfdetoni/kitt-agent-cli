from __future__ import annotations

import datetime
import hashlib
import http.server
import ipaddress
import json
import multiprocessing
import socketserver
import ssl
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from kitt.adapters.providers.backends.kitt_inference import KittInferenceAdapter
from kitt.adapters.providers.client import LLMClient
from kitt.adapters.providers.endpoint_security import ProviderEndpointTrustStore
from kitt.domain.entities import ModelProfile
from kitt.domain.providers import (
    LLMRequest,
    ProviderAuthError,
    ProviderCapabilityError,
    ProviderConnectionError,
    ProviderContextOverflowError,
    ProviderOutputLimitError,
    ProviderProtocolError,
    ProviderRateLimitError,
    ShellResponse,
)


def _generate_ca_and_server_cert(tmp_dir: Path, *, san_dns: str = "localhost", san_ip: str = "127.0.0.1"):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "KITT Test CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True,
                crl_sign=True, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    srv_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, san_dns)])
    san = x509.SubjectAlternativeName(
        [x509.DNSName(san_dns), x509.IPAddress(ipaddress.ip_address(san_ip))]
    )
    srv_cert = (
        x509.CertificateBuilder()
        .subject_name(srv_name)
        .issuer_name(ca_name)
        .public_key(srv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(san, critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(srv_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    ca_pem = tmp_dir / "ca.pem"
    srv_pem = tmp_dir / "srv.pem"
    key_pem = tmp_dir / "srv.key"
    ca_pem.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    srv_pem.write_bytes(srv_cert.public_bytes(serialization.Encoding.PEM))
    key_pem.write_bytes(
        srv_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return ca_pem, srv_pem, key_pem


class _MockInferenceState:
    def __init__(
        self,
        *,
        token: str = "secret-token",
        protocols=None,
        capabilities=None,
        limits=None,
        omit_session_limits: bool = False,
        status_field: str = "status",
        status_value: str = "ready",
        extra_props: Optional[Dict[str, Any]] = None,
        extra_models_root: Optional[Dict[str, Any]] = None,
        extra_model_item: Optional[Dict[str, Any]] = None,
    ):
        self.token = token
        self.server_id = str(uuid.uuid4())
        self.boot_id = str(uuid.uuid4())
        self.loaded_model = "qwen4"
        self.model_fingerprint = "fp-qwen4-v1"
        self.context_window = 32768
        self.session_protocols = protocols if protocols is not None else ["incremental_v1", "full_chat"]
        self.capabilities = capabilities if capabilities is not None else {
            "tools": True, "json_schema": True, "grammar": True, "thinking": True, "shell": True, "cancel": True,
        }
        self.session_limits = limits or {
            "max_body_bytes": 1_048_576,
            "max_messages": 64,
            "max_output_tokens": 4096,
            "ttl_seconds": 300,
            "max_replay_bytes": 1_048_576,
        }
        self.omit_session_limits = omit_session_limits
        self.status_field = status_field
        self.status_value = status_value
        self.extra_props = dict(extra_props or {})
        self.extra_models_root = dict(extra_models_root or {})
        self.extra_model_item = dict(extra_model_item or {})
        self.lock = threading.Lock()
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.replay: Dict[str, tuple[str, Dict[str, Any]]] = {}
        self.deleted_sessions: List[str] = []
        self.cancelled_requests: List[str] = []
        self.probe_counts: Dict[str, int] = {}
        self.generate_calls: List[Dict[str, Any]] = []
        self.full_chat_calls: List[Dict[str, Any]] = []
        self.drop_first_sse = False
        self.simulate_inflight_once = False
        self.simulate_rate_limit_once = False
        self.simulate_length_truncation = False
        self.simulate_fragmented_sse = False
        self.simulate_redirect = False
        self.commit_wins_cancel = False


class _MockInferenceHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

    def __init__(self, addr, state: _MockInferenceState):
        self.state = state
        super().__init__(addr, _MockHandler)


class _MockHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        return

    def _send_json(self, code: int, payload: Dict[str, Any], extra_headers: Optional[Dict[str, str]] = None):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _check_auth(self) -> Optional[str]:
        auth = self.headers.get("Authorization", "")
        if auth == f"Bearer {self.server.state.token}":
            return "owner-1"
        if auth == "Bearer other-owner":
            return "owner-2"
        self._send_json(401, {"error": {"code": "unauthorized", "message": "Invalid bearer token"}})
        return None

    def _read_body(self) -> tuple[bytes, Dict[str, Any]]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return raw, json.loads(raw.decode("utf-8"))

    def do_GET(self):
        st = self.server.state
        if st.simulate_redirect:
            self.send_response(302)
            self.send_header("Location", "https://evil.example/props")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/health":
            self._send_json(200, {"status": "ok"})
            return
        if self._check_auth() is None:
            return
        with st.lock:
            st.probe_counts[self.path] = st.probe_counts.get(self.path, 0) + 1
        if self.path == "/props":
            payload = {
                "provider": "kitt-inference",
                "api_version": 1,
                "server_id": st.server_id,
                "boot_id": st.boot_id,
                "loaded_model": st.loaded_model,
                "model_fingerprint": st.model_fingerprint,
                "context_window": st.context_window,
                "session_protocols": st.session_protocols,
                "capabilities": st.capabilities,
                **st.extra_props,
            }
            if not st.omit_session_limits:
                payload["session_limits"] = st.session_limits
            self._send_json(200, payload)
            return
        if self.path == "/v1/models":
            item = {
                "id": st.loaded_model,
                "loaded": True,
                "context_window": st.context_window,
                "model_fingerprint": st.model_fingerprint,
                "capabilities": st.capabilities,
                **st.extra_model_item,
            }
            self._send_json(200, {
                **st.extra_models_root,
                "data": [item],
            })
            return
        if self.path == "/v1/status":
            self._send_json(200, {
                "server_id": st.server_id,
                "boot_id": st.boot_id,
                st.status_field: st.status_value,
                "active": 0,
                "capacity": 4,
                "queued": 0,
                "estimated_wait_ms": 0.0,
                "prefill_tps": 900.0,
                "decode_tps": 30.0,
                "sample_age_ms": 50.0,
            })
            return
        self._send_json(404, {"error": {"code": "not_found", "message": "Not found"}})

    def do_DELETE(self):
        owner = self._check_auth()
        if owner is None:
            return
        st = self.server.state
        if self.path.startswith("/v1/sessions/"):
            sid = self.path.split("/v1/sessions/", 1)[1]
            with st.lock:
                sess = st.sessions.get(sid)
                if sess is None:
                    self._send_json(410, {"error": {"code": "session_expired", "message": "gone"}})
                    return
                if sess["owner"] != owner:
                    self._send_json(403, {"error": {"code": "forbidden", "message": "other owner"}})
                    return
                st.sessions.pop(sid, None)
                st.deleted_sessions.append(sid)
            self._send_json(200, {"deleted": True, "session_id": sid})
            return
        self._send_json(404, {"error": {"code": "not_found", "message": "Not found"}})

    def do_POST(self):
        owner = self._check_auth()
        if owner is None:
            return
        st = self.server.state
        raw_bytes, body = self._read_body()

        if self.path == "/v1/sessions":
            sid = "sess-" + uuid.uuid4().hex[:12]
            with st.lock:
                st.sessions[sid] = {
                    "owner": owner,
                    "revision": 0,
                    "model": body.get("model"),
                    "messages": [],
                }
            self._send_json(201, {
                "session_id": sid,
                "revision": 0,
                "model_fingerprint": st.model_fingerprint,
                "context_window": st.context_window,
                "ttl_seconds": 300,
            })
            return

        if self.path.startswith("/v1/sessions/") and self.path.endswith("/cancel"):
            sid = self.path.split("/v1/sessions/", 1)[1].rsplit("/cancel", 1)[0]
            st.cancelled_requests.append(str(body.get("request_id")))
            if st.commit_wins_cancel:
                with st.lock:
                    sess = st.sessions.get(sid)
                    if sess:
                        sess["revision"] += 1
                        rev = sess["revision"]
                    else:
                        rev = 1
                self._send_json(200, {"committed": True, "revision": rev, "request_id": body.get("request_id")})
            else:
                self._send_json(202, {"cancelled": True, "committed": False, "request_id": body.get("request_id")})
            return

        if self.path.startswith("/v1/sessions/") and self.path.endswith("/generate"):
            sid = self.path.split("/v1/sessions/", 1)[1].rsplit("/generate", 1)[0]
            req_id = str(body.get("request_id") or "")
            body_hash = hashlib.sha256(raw_bytes).hexdigest()

            if st.simulate_rate_limit_once:
                st.simulate_rate_limit_once = False
                self._send_json(429, {"error": {"code": "rate_limit", "message": "busy"}}, {"Retry-After": "0.05"})
                return

            if st.simulate_inflight_once:
                st.simulate_inflight_once = False
                self._send_json(409, {"error": {"code": "in_flight", "message": "still running"}})
                return

            with st.lock:
                sess = st.sessions.get(sid)
                if sess is None:
                    self._send_json(410, {"error": {"code": "session_expired", "message": "expired"}})
                    return
                if sess["owner"] != owner:
                    self._send_json(403, {"error": {"code": "forbidden", "message": "different principal"}})
                    return
                if req_id in st.replay:
                    prev_hash, prev_resp = st.replay[req_id]
                    if prev_hash != body_hash:
                        self._send_json(409, {"error": {"code": "request_id_conflict", "message": "body mismatch"}})
                        return
                    self._send_json(200, prev_resp)
                    return
                base_rev = body.get("base_revision")
                if base_rev != sess["revision"]:
                    self._send_json(409, {"error": {"code": "revision_conflict", "message": f"expected {sess['revision']}"}})
                    return
                append = body.get("append") or []
                sess["messages"].extend(append)
                sess["revision"] += 1
                new_rev = sess["revision"]
                reply_text = f"rev-{new_rev}:ok"
                if st.simulate_length_truncation:
                    reply_text = '<kitt-tool>{"name":"kitt_runtime","arguments":{"operation":"shell"'
                elif (body.get("generation") or {}).get("grammar") or body.get("generation", {}).get("response_format"):
                    reply_text = json.dumps({"operation": "final_response", "arguments": {"content": reply_text}})
                sess["messages"].append({"role": "assistant", "content": reply_text})
                resp_obj = {
                    "session_id": sid,
                    "request_id": req_id,
                    "revision": new_rev,
                    "committed": True,
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": reply_text},
                        "finish_reason": "length" if st.simulate_length_truncation else "stop",
                    }],
                    "usage": {
                        "prompt_tokens": 100 + new_rev * 10,
                        "completion_tokens": 8,
                        "prompt_tokens_details": {"cached_tokens": 90 if new_rev > 1 else 0},
                    },
                    "timings": {"prompt_n": 10 if new_rev > 1 else 100, "prefill_tps": 950.0, "decode_tps": 32.0},
                }
                st.replay[req_id] = (body_hash, resp_obj)
                st.generate_calls.append({"session_id": sid, "base_revision": base_rev, "append": append, "request_id": req_id})

            stream = bool((body.get("generation") or {}).get("stream", True))
            if not stream:
                self._send_json(200, resp_obj)
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            def _write_chunk(b: bytes):
                self.wfile.write(f"{len(b):x}\r\n".encode("ascii") + b + b"\r\n")
                self.wfile.flush()

            if st.drop_first_sse:
                st.drop_first_sse = False
                _write_chunk(b'data: {"choices":[{"index":0,"delta":{"content":"partial-"}}]}\n\n')
                self.close_connection = True
                return

            if st.simulate_fragmented_sse:
                # Split multibyte UTF-8 'é' across SSE chunks and keep partial delta
                _write_chunk(b'data: {"choices":[{"index":0,"delta":{"content":"caf\\u00e9-"}}]}\n\n')
                _write_chunk(f'data: {json.dumps({"choices": [{"index": 0, "delta": {"content": reply_text}, "finish_reason": resp_obj["choices"][0]["finish_reason"]}]})}\n\n'.encode("utf-8"))
            else:
                _write_chunk(f'data: {json.dumps({"choices": [{"index": 0, "delta": {"content": reply_text}, "finish_reason": resp_obj["choices"][0]["finish_reason"]}]})}\n\n'.encode("utf-8"))

            term = {
                "session_id": sid,
                "request_id": req_id,
                "revision": new_rev,
                "committed": True,
                "usage": resp_obj["usage"],
                "timings": resp_obj["timings"],
            }
            _write_chunk(f"data: {json.dumps(term)}\n\n".encode("utf-8"))
            _write_chunk(b"data: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            return

        if self.path == "/v1/chat/completions":
            st.full_chat_calls.append(body)
            self._send_json(200, {
                "id": "chatcmpl-1",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "full-chat-ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 0}},
            })
            return

        self._send_json(404, {"error": {"code": "not_found", "message": "Not found"}})


def _start_server(state: _MockInferenceState, *, tls_files=None):
    srv = _MockInferenceHTTPServer(("127.0.0.1", 0), state)
    if tls_files is not None:
        _ca_pem, srv_pem, key_pem = tls_files
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(srv_pem), keyfile=str(key_pem))
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    scheme = "https" if tls_files else "http"
    return srv, f"{scheme}://127.0.0.1:{port}"


def _make_req(origin: str, messages: List[Dict[str, str]], **kw) -> LLMRequest:
    return LLMRequest(
        model=kw.pop("model", "qwen4"),
        messages=messages,
        system_prompt=kw.pop("system_prompt", "Be concise."),
        base_url=origin,
        api_key=kw.pop("api_key", "secret-token"),
        max_output_tokens=kw.pop("max_output_tokens", 256),
        temperature=0.0,
        conversation_key=kw.pop("conversation_key", "conv-1"),
        **kw,
    )


def test_c01_c02_c08_c09_c10_incremental_and_replay_vectors(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "home"))
    state = _MockInferenceState()
    srv, origin = _start_server(state)
    adapter = KittInferenceAdapter()
    try:
        # C01: create/generate/append revisions 1 and 2 with delta-only append
        usages = []
        r1 = "".join(adapter.stream(_make_req(
            origin,
            [{"role": "user", "content": "turn 1"}],
            usage_callback=usages.append,
            request_metadata={"workspace_id": "ws-a", "agent_id": "main", "projection_id": "0"},
        )))
        assert r1 == "rev-1:ok"
        assert len(state.generate_calls[0]["append"]) == 2  # system + user

        r2 = "".join(adapter.stream(_make_req(
            origin,
            [
                {"role": "user", "content": "turn 1"},
                {"role": "assistant", "content": "rev-1:ok"},
                {"role": "user", "content": "turn 2"},
            ],
            usage_callback=usages.append,
            request_metadata={"workspace_id": "ws-a", "agent_id": "main", "projection_id": "0"},
        )))
        assert r2 == "rev-2:ok"
        assert state.generate_calls[1]["base_revision"] == 1
        assert state.generate_calls[1]["append"] == [{"role": "user", "content": "turn 2"}]
        assert len(usages) == 2
        assert usages[0]["inference_reused_messages"] == 0
        assert usages[1]["inference_reused_messages"] == 3
        assert usages[0]["ttft_ms"] >= 0
        assert usages[0]["finish_reason"] == "stop"

        # C02: drop stream before [DONE], replay once with same request_id & 1 inference + 1 usage
        state.drop_first_sse = True
        r3 = "".join(adapter.stream(_make_req(
            origin,
            [
                {"role": "user", "content": "turn 1"},
                {"role": "assistant", "content": "rev-1:ok"},
                {"role": "user", "content": "turn 2"},
                {"role": "assistant", "content": "rev-2:ok"},
                {"role": "user", "content": "turn 3"},
            ],
            usage_callback=usages.append,
            request_metadata={"workspace_id": "ws-a", "agent_id": "main", "projection_id": "0"},
        )))
        assert r3 == "rev-3:ok"
        assert len(state.generate_calls) == 3  # server executed generation once despite replay
        assert len(usages) == 3
        assert usages[2]["inference_reused_messages"] == 5
        assert "ttft_ms" not in usages[2]

        # Two workspaces isolate cursors cleanly
        r_ws_b = "".join(adapter.stream(_make_req(
            origin,
            [{"role": "user", "content": "ws-b turn 1"}],
            request_metadata={"workspace_id": "ws-b", "agent_id": "main", "projection_id": "0"},
        )))
        assert r_ws_b == "rev-1:ok"
        assert len(state.sessions) == 2

        # C09: retroactive compaction (edit earlier message) creates new session and deletes previous
        prev_sids = set(state.sessions)
        r_compact = "".join(adapter.stream(_make_req(
            origin,
            [{"role": "user", "content": "compacted summary"}],
            request_metadata={"workspace_id": "ws-a", "agent_id": "main", "projection_id": "1"},
        )))
        assert r_compact == "rev-1:ok"
        assert len(state.deleted_sessions) == 1
        assert state.deleted_sessions[0] in prev_sids

        # C08: length truncation raises ProviderOutputLimitError without yielding partial action
        state.simulate_length_truncation = True
        with pytest.raises(ProviderOutputLimitError):
            list(adapter.stream(_make_req(
                origin,
                [{"role": "user", "content": "truncated"}],
                request_metadata={"workspace_id": "ws-a", "agent_id": "main", "projection_id": "2"},
            )))
    finally:
        adapter.close()
        srv.shutdown()
        srv.server_close()


def test_same_alias_new_checkpoint_does_not_reuse_old_incremental_cursor(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "home"))
    state = _MockInferenceState()
    srv, origin = _start_server(state)
    adapter = KittInferenceAdapter(static_ttl=0)
    usages = []
    first = [{"role": "user", "content": "turn 1"}]
    try:
        assert "".join(adapter.stream(_make_req(origin, first, usage_callback=usages.append))) == "rev-1:ok"
        state.model_fingerprint = "fp-qwen4-v2"  # same alias and server boot
        more = [*first, {"role": "assistant", "content": "rev-1:ok"}, {"role": "user", "content": "turn 2"}]
        assert "".join(adapter.stream(_make_req(origin, more, usage_callback=usages.append))) == "rev-1:ok"
        assert state.generate_calls[-1]["base_revision"] == 0
        assert len(state.generate_calls[-1]["append"]) == 4
        assert [u["inference_reused_messages"] for u in usages] == [0, 0]
    finally:
        srv.shutdown()
        srv.server_close()


def test_c03_c04_c05_c06_c07_c10_conflicts_limits_tls_and_coalescing(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "home"))
    ca_pem, srv_pem, key_pem = _generate_ca_and_server_cert(tmp_path)
    state = _MockInferenceState()
    srv, origin = _start_server(state, tls_files=(ca_pem, srv_pem, key_pem))
    adapter = KittInferenceAdapter()
    try:
        # Untrusted CA fails closed
        with pytest.raises(ProviderAuthError):
            adapter.probe_props(origin, api_key="secret-token")

        # Valid private CA succeeds, and concurrent probes coalesce to 1 HTTP GET
        with ThreadPoolExecutor(max_workers=6) as pool:
            props_list = list(pool.map(
                lambda _: adapter.probe_props(origin, api_key="secret-token", ca_file=str(ca_pem)),
                range(6),
            ))
        assert len({p.server_id for p in props_list}) == 1
        assert state.probe_counts.get("/props", 0) == 1

        # Mismatched expected_server_id fails closed
        with pytest.raises(ProviderAuthError):
            adapter.probe_props(origin, api_key="secret-token", ca_file=str(ca_pem), expected_server_id=str(uuid.uuid4()))

        # C03: 409 in_flight waits and succeeds; C04: 429 respects Retry-After
        state.simulate_inflight_once = True
        state.simulate_rate_limit_once = True
        out = "".join(adapter.stream(_make_req(
            origin,
            [{"role": "user", "content": "hi"}],
            request_metadata={"ca_file": str(ca_pem), "stream": False},
        )))
        assert out == "rev-1:ok"

        # C07: message/output limits enforced before sending
        with pytest.raises(ProviderContextOverflowError):
            list(adapter.stream(_make_req(
                origin,
                [{"role": "user", "content": "m"}] * 70,
                request_metadata={"ca_file": str(ca_pem)},
            )))
        with pytest.raises(ProviderProtocolError):
            list(adapter.stream(_make_req(
                origin,
                [{"role": "user", "content": "m"}],
                max_output_tokens=99999,
                request_metadata={"ca_file": str(ca_pem)},
            )))

        # C06: boot_id restart invalidates session and starts clean
        state.boot_id = str(uuid.uuid4())
        adapter._invalidate_static(origin)
        out2 = "".join(adapter.stream(_make_req(
            origin,
            [{"role": "user", "content": "after restart"}],
            request_metadata={"ca_file": str(ca_pem), "stream": False},
        )))
        assert out2 == "rev-1:ok"

        # C05: commit wins cancel updates cursor cleanly without yielding action
        state.commit_wins_cancel = True
        sid = next(iter(state.sessions))
        cancel_res = adapter.cancel_generation(origin, sid, "req-x", api_key="secret-token", ca_file=str(ca_pem))
        assert cancel_res["committed"] is True

        # C07: other owner receives 403 -> ProviderAuthError
        with pytest.raises(ProviderAuthError):
            adapter.delete_session(origin, sid, api_key="other-owner", ca_file=str(ca_pem))

        # C10: full_chat only when incremental_v1 absent on same authorized origin
        state.session_protocols = ["full_chat"]
        adapter._invalidate_static(origin)
        out_fc = "".join(adapter.stream(_make_req(
            origin,
            [{"role": "user", "content": "full chat"}],
            request_metadata={"ca_file": str(ca_pem), "stream": False},
        )))
        assert out_fc == "full-chat-ok"
        assert len(state.full_chat_calls) == 1

        # Redirect is rejected
        state.simulate_redirect = True
        adapter._invalidate_static(origin)
        with pytest.raises(ProviderProtocolError):
            adapter.probe_props(origin, api_key="secret-token", ca_file=str(ca_pem), force=True)
    finally:
        adapter.close()
        srv.shutdown()
        srv.server_close()


def test_capability_refusal_and_no_llamacpp_tokenize(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "home"))
    state = _MockInferenceState(capabilities={"tools": False, "json_schema": False, "grammar": False, "thinking": False, "shell": False})
    srv, origin = _start_server(state)
    adapter = KittInferenceAdapter()
    try:
        with pytest.raises(ProviderCapabilityError):
            list(adapter.stream(_make_req(
                origin,
                [{"role": "user", "content": "think"}],
                think=True,
            )))
        profile = ModelProfile(backend="kitt-inference", protocol="kitt-inference", model="qwen4", base_url=origin, supports_grammar=True)
        assert LLMClient.exact_token_counter(profile) is None
    finally:
        adapter.close()
        srv.shutdown()
        srv.server_close()


def _trust_worker(path_str: str, origin: str) -> None:
    ProviderEndpointTrustStore(Path(path_str)).trust("kitt-inference", origin)


def test_multiprocess_trust_store_locking(tmp_path):
    trust_path = tmp_path / "private" / "trust.json"
    origins = [f"https://node-{i}.lan:8443" for i in range(12)]
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_trust_worker, args=(str(trust_path), o)) for o in origins]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=15)
        assert p.exitcode == 0
    store = ProviderEndpointTrustStore(trust_path)
    assert all(store.is_trusted("kitt-inference", o) for o in origins)


def test_kitt_inference_v01_wire_compatibility(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "home"))
    state = _MockInferenceState(
        protocols=[],
        capabilities=["sse", "full_chat"],
        omit_session_limits=True,
        status_field="state",
        status_value="idle_unloaded",
        extra_props={
            "role": "model",
            "model_alias": "qwen4",
            "total_slots": 1,
            "n_ctx_train": 32768,
            "build_info": "b1",
        },
        extra_models_root={"object": "list"},
        extra_model_item={"object": "model", "created": 1, "owned_by": "kitt", "meta": {"n_ctx_train": 32768}},
    )
    state.model_fingerprint = None
    srv, origin = _start_server(state)
    adapter = KittInferenceAdapter()
    try:
        props = adapter.probe_props(origin, api_key="secret-token")
        assert props.session_limits == {}
        assert props.capabilities == {"sse": True, "full_chat": True}
        assert props.session_protocols == ()

        _, models = adapter.probe_models(origin, api_key="secret-token")
        assert len(models) == 1
        assert models[0].id == "qwen4"
        assert set(models[0].capabilities) == {"sse", "full_chat"}

        st1 = adapter.probe_status(origin, api_key="secret-token")
        assert st1.status == "idle_unloaded"

        state.status_value = "ready"
        st2 = adapter.probe_status(origin, api_key="secret-token", force=True)
        assert st2.status == "ready"

        out = "".join(adapter.stream(_make_req(origin, [{"role": "user", "content": "hi"}])))
        assert out == "full-chat-ok"
        assert len(state.full_chat_calls) == 1

        code, msg = adapter._parse_error_payload('{"error":{"message":"missing key","type":"invalid_api_key"}}')
        assert (code, msg) == ("invalid_api_key", "missing key")
    finally:
        adapter.close()
        srv.shutdown()
        srv.server_close()


def test_kitt_session_alias_routes_to_incremental(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "home"))
    state = _MockInferenceState(protocols=["kitt-session/1"])
    srv, origin = _start_server(state)
    adapter = KittInferenceAdapter()
    try:
        out = "".join(adapter.stream(_make_req(origin, [{"role": "user", "content": "hi"}])))
        assert out == "rev-1:ok"
        assert len(state.generate_calls) == 1
    finally:
        adapter.close()
        srv.shutdown()
        srv.server_close()


def test_current_server_prefers_full_chat_over_experimental_session(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "home"))
    state = _MockInferenceState(
        protocols=["kitt-session/1"],
        capabilities=["sse", "full_chat"],
        limits={"max_messages": 1, "max_output_tokens": 1, "max_body_bytes": 16},
    )
    srv, origin = _start_server(state)
    adapter = KittInferenceAdapter()
    try:
        out = "".join(adapter.stream(_make_req(origin, [{"role": "user", "content": "hi"}])))
        assert out == "full-chat-ok"
        assert len(state.full_chat_calls) == 1
        assert not state.sessions
    finally:
        adapter.close()
        srv.shutdown()
        srv.server_close()


def test_full_chat_connection_drop_is_not_replayed(monkeypatch):
    adapter = KittInferenceAdapter(clock=lambda: 0.0)
    calls = []

    def disconnected(**kwargs):
        calls.append(kwargs)
        raise ProviderConnectionError("connection dropped")

    monkeypatch.setattr(adapter, "_execute_sse_or_json", disconnected)
    with pytest.raises(ProviderConnectionError):
        adapter._send_with_single_replay(
            url="http://127.0.0.1/v1/chat/completions", body_bytes=b"{}",
            request_id="chat-1", session_id=None, origin="http://127.0.0.1",
            api_key=None, ca_file=None, use_stream=True, max_body=1024,
            deadline=10, timeout=10, cursor_key=None,
        )
    assert len(calls) == 1


def test_reasoning_budget_for_effort_boundaries():
    from kitt.domain.local_model import reasoning_budget_for_effort

    expected = {
        None: ("medium", 512),
        0: ("none", 0),
        -5: ("none", 0),
        1: ("low", 128),
        25: ("low", 128),
        26: ("medium", 512),
        50: ("medium", 512),
        60: ("medium", 512),
        61: ("high", 1024),
        85: ("high", 1024),
        86: ("max", 2048),
        100: ("max", 2048),
        200: ("max", 2048),
    }
    for effort, want in expected.items():
        assert reasoning_budget_for_effort(effort) == want


def test_kitt_inference_reasoning_effort_and_thinking_budget_negotiation(tmp_path, monkeypatch):
    from kitt.adapters.providers.backends.kitt_inference import InferenceProps

    monkeypatch.setenv("KITT_HOME", str(tmp_path / "home"))
    adapter = KittInferenceAdapter()

    def _props(caps: Dict[str, Any]) -> InferenceProps:
        return InferenceProps(
            origin="http://127.0.0.1:8080",
            server_id="srv-1",
            boot_id="boot-1",
            loaded_model="qwen4",
            model_fingerprint="fp-1",
            context_window=16384,
            session_protocols=("incremental_v1",),
            capabilities=caps,
            session_limits={"max_output_tokens": 2048},
            fetched_at=1.0,
        )

    try:
        caps_no_budget = {"thinking": True}
        for effort, want_think, want_label in [
            (0, False, "none"),
            (20, True, "low"),
            (50, True, "medium"),
            (80, True, "high"),
            (95, True, "max"),
        ]:
            gen = adapter._validate_request_capabilities(
                _make_req("http://127.0.0.1:8080", [{"role": "user", "content": "hi"}], reasoning_effort=effort),
                _props(caps_no_budget),
            )
            assert gen["thinking"] is want_think
            assert gen["reasoning_effort"] == want_label
            assert "thinking_budget" not in gen
            assert gen["max_tokens"] == 256

        caps_with_budget = {"thinking": True, "thinking_budget": True}
        for effort, want_label, want_budget in [
            (0, "none", 0),
            (20, "low", 128),
            (50, "medium", 512),
            (80, "high", 1024),
            (95, "max", 2048),
        ]:
            gen = adapter._validate_request_capabilities(
                _make_req("http://127.0.0.1:8080", [{"role": "user", "content": "hi"}], reasoning_effort=effort),
                _props(caps_with_budget),
            )
            assert gen["reasoning_effort"] == want_label
            assert gen["thinking_budget"] == want_budget
            assert gen["max_tokens"] == 256

        gen_off = adapter._validate_request_capabilities(
            _make_req("http://127.0.0.1:8080", [{"role": "user", "content": "hi"}], think=False, reasoning_effort=80),
            _props(caps_with_budget),
        )
        assert gen_off["thinking"] is False
        assert gen_off["reasoning_effort"] == "none"
        assert gen_off["thinking_budget"] == 0

        gen_forced_on = adapter._validate_request_capabilities(
            _make_req("http://127.0.0.1:8080", [{"role": "user", "content": "hi"}], think=True, reasoning_effort=0),
            _props(caps_with_budget),
        )
        assert gen_forced_on["thinking"] is True
        assert gen_forced_on["reasoning_effort"] == "low"
        assert gen_forced_on["thinking_budget"] == 128

        gen_unsupported = adapter._validate_request_capabilities(
            _make_req("http://127.0.0.1:8080", [{"role": "user", "content": "hi"}], think=None, reasoning_effort=50),
            _props({"thinking": False}),
        )
        assert "thinking" not in gen_unsupported
        assert "reasoning_effort" not in gen_unsupported
        assert "thinking_budget" not in gen_unsupported
    finally:
        adapter.close()


def test_llm_client_does_not_forward_reasoning_effort_on_kitt_proxy(tmp_path, monkeypatch):
    import kitt.adapters.providers.client as client_mod
    from kitt.adapters.providers.auth import ProviderAuthService
    from kitt.adapters.providers.registry import ProviderRegistry

    monkeypatch.setenv("KITT_HOME", str(tmp_path / "home"))
    captured: List[LLMRequest] = []
    trust = ProviderEndpointTrustStore(tmp_path / "trust.json")
    trust.trust("kitt-proxy", "http://127.0.0.1:3000")
    trust.trust("kitt-inference", "http://127.0.0.1:8080")

    class _FakeAdapter:
        def stream(self, req: LLMRequest):
            captured.append(req)
            yield "ok"

    fake_adapter = _FakeAdapter()
    reg = ProviderRegistry(auth_service=ProviderAuthService(), endpoint_policy=trust)
    monkeypatch.setattr(reg, "get_adapter_for_protocol", lambda _proto: fake_adapter)
    monkeypatch.setattr(reg, "get_adapter_for_provider", lambda _provider: fake_adapter)

    monkeypatch.setattr(
        client_mod,
        "discover_kitt_proxy_capabilities",
        lambda *_a, **_kw: client_mod.KittProxyCapabilities(discovered=False),
    )

    proxy_profile = ModelProfile(
        backend="kitt-proxy",
        protocol="openai-chat",
        model="gpt-5",
        base_url="http://127.0.0.1:3000",
        api_key="tok",
    )
    proxy_client = LLMClient(proxy_profile, registry=reg, endpoint_policy=trust)
    assert "".join(proxy_client.chat_stream([{"role": "user", "content": "hi"}], reasoning_effort=80)) == "ok"
    assert captured[-1].reasoning_effort is None

    local_profile = ModelProfile(
        backend="kitt-inference",
        protocol="kitt-inference",
        model="qwen4",
        base_url="http://127.0.0.1:8080",
    )
    local_client = LLMClient(local_profile, registry=reg, endpoint_policy=trust)
    assert "".join(local_client.chat_stream([{"role": "user", "content": "hi"}], reasoning_effort=80)) == "ok"
    assert captured[-1].reasoning_effort == 80
