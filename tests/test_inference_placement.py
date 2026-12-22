from __future__ import annotations

import base64
import copy
import io
import json
from unittest.mock import Mock

import pytest

from kitt.adapters.providers import inference_placement as p
from kitt.adapters.providers.endpoint_security import ProviderEndpointTrustStore, inference_credential_ref
from kitt.adapters.providers.inference_registry import InferenceRegistry
from kitt.interface.cli.main import main as cli_main


FP = "sha256:" + "a" * 64
LAYOUT = "b" * 64
PREFIX = "c" * 64
KEY = "x" * 32
CAP = {"protocol": "kitt-state/1", "owner": "admin", "layout_fingerprint": LAYOUT,
       "max_state_bytes": 1024, "slots": 1, "max_prefill_tokens": 2048}
DESC = {"model_fingerprint": FP, "layout_fingerprint": LAYOUT,
        "prefix_sha256": PREFIX, "tokens": 1000, "state_bytes": 24}
SOURCES = {
    "source": {"name": "source", "origin": "http://127.0.0.1:18001",
               "enabled": True, "server_id": "source-id"},
    "target": {"name": "target", "origin": "http://127.0.0.1:18002",
               "enabled": True, "server_id": "target-id"},
}


@pytest.fixture
def peers(monkeypatch):
    registry, trust, auth = Mock(), Mock(), Mock()
    records = copy.deepcopy(SOURCES)
    registry.get_server.side_effect = records.get
    monkeypatch.setattr(p, "resolve_endpoint_credential", lambda *_a, **_kw: KEY)
    return records, registry, trust, auth


class Wire:
    def __init__(self):
        self.calls = []
        self.fp = FP
        self.layout = LAYOUT
        self.speed = 20.0
        self.age = 100
        self.import_tokens = 1000
        self.export_prefix = PREFIX
        self.supported = True

    def request(self, peer, path, *, body=None, max_bytes=p._META_CAP):
        self.calls.append((peer.name, path, body))
        if path == "/props":
            return {"provider": "kitt-inference", "api_version": 1, "server_id": peer.server_id,
                    "boot_id": peer.name, "loaded_model": "tiny",
                    "model_fingerprint": self.fp if peer.name == "target" else FP, "context_window": 2048}
        if path == "/v1/oecp/capabilities":
            cap = {**CAP, "layout_fingerprint": self.layout} if peer.name == "target" else CAP
            return {"oecp_version": "1.0", "engine": {"server_id": peer.server_id, "boot_id": peer.name}, "models": [{"model_id": "tiny",
                     "model_fingerprint": self.fp if peer.name == "target" else FP,
                     "kitt_state_handoff": cap if self.supported else None}]}
        if path == "/v1/kitt/state/descriptor":
            return DESC
        if path == "/v1/status":
            return {"server_id": peer.server_id, "boot_id": peer.name, "state": "ready",
                    "prefill_tps": self.speed, "sample_age_ms": self.age}
        if path == "/v1/kitt/state/export":
            return {**DESC, "prefix_sha256": self.export_prefix,
                    "state": base64.b64encode(b"z" * 24).decode()}
        if path == "/v1/kitt/state/import":
            assert body["state"] == base64.b64encode(b"z" * 24).decode()
            assert body["prefix_sha256"] == PREFIX
            return {"imported_tokens": self.import_tokens, "model_fingerprint": FP,
                    "layout_fingerprint": LAYOUT, "prefix_sha256": PREFIX}
        pytest.fail("unexpected transport call")


def run(peers, wire, **kw):
    _, registry, trust, auth = peers
    return p.place_prefix(registry=registry, trust=trust, auth=auth, source="source",
                          target="target", model="tiny", workspace=".", link_mbps=100,
                          overhead_ms=20, transport=wire, **kw)


def test_diagnostic_never_exports_or_sends_state(peers):
    wire = Wire()
    result = run(peers, wire)
    assert result["decision"] == "transfer" and not result["transferred"]
    assert result["prefix_sha256"] == PREFIX
    assert all("state" not in (body or {}) for _, _, body in wire.calls)


def test_actual_relay_to_only_explicit_target(peers):
    wire = Wire()
    result = run(peers, wire, execute=True, prefix_sha256=PREFIX)
    assert result["transferred"] and not result["cache_hit_verified"]
    assert [(name, path) for name, path, _ in wire.calls if path.endswith(("/export", "/import"))] == [
        ("source", "/v1/kitt/state/export"), ("target", "/v1/kitt/state/import")]
    assert "state" not in result


@pytest.mark.parametrize("attribute,value", [("fp", "different"), ("layout", "d" * 64), ("supported", False)])
def test_incompatible_peer_never_exports(peers, attribute, value):
    wire = Wire()
    setattr(wire, attribute, value)
    with pytest.raises(p.PlacementError):
        run(peers, wire, execute=True, prefix_sha256=PREFIX)
    assert not any(path.endswith(("/export", "/import")) for _, path, _ in wire.calls)


@pytest.mark.parametrize("attribute,value", [("speed", 1e9), ("speed", None), ("age", 60001), ("age", float("nan"))])
def test_expensive_or_unknown_cost_never_exports(peers, attribute, value):
    wire = Wire()
    setattr(wire, attribute, value)
    result = run(peers, wire, execute=True, prefix_sha256=PREFIX)
    assert result["decision"] == "replay_locally" and not result["transferred"]
    assert not any(path.endswith(("/export", "/import")) for _, path, _ in wire.calls)


def test_prefix_must_be_pinned_before_execution(peers):
    wire = Wire()
    for digest in (None, "d" * 64):
        with pytest.raises(p.PlacementError):
            run(peers, wire, execute=True, prefix_sha256=digest)
    assert not any(path.endswith(("/export", "/import")) for _, path, _ in wire.calls)


def test_export_changed_never_reaches_target(peers):
    wire = Wire()
    wire.export_prefix = "d" * 64
    with pytest.raises(p.PlacementError):
        run(peers, wire, execute=True, prefix_sha256=PREFIX)
    assert not any(path.endswith("/import") for _, path, _ in wire.calls)


@pytest.mark.parametrize("url", ["https://example.org", "http://192.168.1.3:18002", "https://169.254.169.254"])
def test_unapproved_egress_rejected_before_requests(peers, url):
    peers[0]["target"]["origin"] = url
    wire = Wire()
    with pytest.raises(p.PlacementError):
        run(peers, wire, execute=True, prefix_sha256=PREFIX)
    assert not wire.calls


def test_cli_through_bounded_transport(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "state"))
    trust = ProviderEndpointTrustStore()
    registry = InferenceRegistry(trust_store=trust)
    for entry in SOURCES.values():
        registry.add_server(name=entry["name"], url=entry["origin"], server_id=entry["server_id"],
                            credential_ref=inference_credential_ref(entry["origin"]))
    monkeypatch.setattr(p, "resolve_endpoint_credential", lambda *_a, **_kw: KEY)
    wire = Wire()
    origins = {v["origin"]: v for v in SOURCES.values()}
    def send(req, **kw):
        assert kw["local_only"] and req.get_header("Authorization") == "Bearer " + KEY
        origin = next(o for o in origins if req.full_url.startswith(o + "/"))
        rec = origins[origin]
        peer = p.Peer(rec["name"], origin, rec["server_id"], None, KEY)
        body = json.loads(req.data) if req.data else None
        data = wire.request(peer, req.full_url.removeprefix(origin), body=body, max_bytes=kw["max_body_bytes"])
        return io.BytesIO(json.dumps(data).encode())
    monkeypatch.setattr(p, "secure_urlopen", send)
    assert cli_main(["inference", "placement", "source", "target", "--model", "tiny",
                     "--link-mbps", "100", "--overhead-ms", "20", "--execute", "--prefix-sha256", PREFIX]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["transferred"] and KEY not in json.dumps(output)


class ColdWire(Wire):
    def __init__(self, token_request):
        super().__init__()
        self.token_request = token_request
        self.digest = p._token_input(token_request)[2]
        self.desc = {**DESC, "prefix_sha256": self.digest, "tokens": len(token_request["tokens"])}
        self.decode_cached = len(token_request["tokens"])

    def request(self, peer, path, *, body=None, max_bytes=p._META_CAP):
        if path == "/v1/oecp/capabilities":
            result = super().request(peer, path, body=body, max_bytes=max_bytes)
            result = copy.deepcopy(result)
            result["models"][0]["kitt_state_handoff"].update(raw_prefill=True, raw_decode=True, max_decode_tokens=256)
            return result
        if path == "/v1/status":
            result = super().request(peer, path, body=body, max_bytes=max_bytes)
            result["prefill_tps"] = 20.0 if peer.name == "target" else 200.0
            return result
        if path == "/v1/kitt/state/prefill":
            self.calls.append((peer.name, path, body))
            assert body["tokens"] == self.token_request["tokens"] and body["anchor"] == self.token_request["anchor"]
            return self.desc
        if path == "/v1/kitt/state/export":
            self.calls.append((peer.name, path, body))
            assert body["prefix_sha256"] == self.digest
            return {**self.desc, "state": base64.b64encode(b"z" * 24).decode()}
        if path == "/v1/kitt/state/import":
            self.calls.append((peer.name, path, body))
            return {**self.desc, "imported_tokens": self.desc["tokens"]}
        if path == "/v1/kitt/state/decode":
            self.calls.append((peer.name, path, body))
            assert body["prefix_sha256"] == self.digest
            assert body["tokens"] == self.token_request["tokens"]
            return {**self.desc, "cached_tokens": self.decode_cached, "prompt_tokens": self.desc["tokens"] + 1,
                    "token_ids": [20, 21], "text": "ok", "finish_reason": "length"}
        return super().request(peer, path, body=body, max_bytes=max_bytes)


def test_cold_prefill_decode_is_an_actual_two_node_path(peers):
    tokens = {"tokens": [1, 2] * 500, "anchor": 3}
    wire = ColdWire(tokens)
    diag = run(peers, wire, token_request=tokens, prefill=True, generate=2)
    assert diag["state_size_is_upper_bound"] and diag["decision"] == "transfer"
    assert all(not path.endswith("/prefill") for _, path, _ in wire.calls)
    result = run(peers, wire, token_request=tokens, prefill=True, generate=2,
                 execute=True, prefix_sha256=diag["prefix_sha256"])
    assert result["transferred"] and result["cache_hit_verified"]
    assert result["token_ids"] == [20, 21]
    assert [(name, path.rsplit("/", 1)[1]) for name, path, _ in wire.calls if path.startswith("/v1/kitt/state/")] == [
        ("source", "prefill"), ("source", "export"), ("target", "import"), ("target", "decode")]


def test_cold_decode_does_not_claim_success_without_exact_cached_prefix(peers):
    tokens = {"tokens": [1, 2] * 500, "anchor": 3}
    wire = ColdWire(tokens)
    wire.decode_cached = 999
    with pytest.raises(p.PlacementError, match="exact reuse"):
        run(peers, wire, token_request=tokens, prefill=True, generate=2,
            execute=True, prefix_sha256=wire.digest)
    assert wire.calls[-1][1] == "/v1/kitt/state/decode"


def test_raw_prefill_never_sent_without_explicit_advertisement(peers):
    tokens = {"tokens": [1, 2] * 500, "anchor": 3}
    wire = Wire()
    with pytest.raises(p.PlacementError, match="does not advertise"):
        run(peers, wire, token_request=tokens, prefill=True)
    assert all(not path.endswith("/prefill") for _, path, _ in wire.calls)


def test_explicit_calibration_rates_only_for_ready_identity(peers):
    wire = Wire()
    wire.speed = None
    result = run(peers, wire, target_prefill_tps=20.0)
    assert result["decision"] == "transfer"
    assert result["target_prefill_rate_source"] == "operator_calibration"
    with pytest.raises(p.PlacementError):
        run(peers, wire, target_prefill_tps=float("inf"))


def test_placement_transport_uses_bounded_operation_timeouts_without_replay(monkeypatch):
    from kitt.adapters.providers.http_security import _ACTIVE_CANCELLATION

    observed = []
    def send(req, **kw):
        observed.append(kw["timeout"])
        assert kw["local_only"]
        assert _ACTIVE_CANCELLATION.get().allow_connection_replay is False
        return io.BytesIO(b'{}')
    monkeypatch.setattr(p, "secure_urlopen", send)
    wire = p.PlacementTransport()
    peer = p.Peer("source", SOURCES["source"]["origin"], "source-id", None, KEY)
    for path in ("/props", "/v1/kitt/state/export", "/v1/kitt/state/import",
                 "/v1/kitt/state/prefill", "/v1/kitt/state/decode"):
        wire.request(peer, path)
    assert observed == [15, 120, 120, 180, 180]
