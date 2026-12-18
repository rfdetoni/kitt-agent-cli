from __future__ import annotations

import subprocess
import sys
import uuid

import pytest

from kitt.adapters.providers.inference_discovery import (
    discover_kitt_inference_servers,
    is_permitted_lan_address,
    parse_mdns_service_record,
)
from kitt.domain.inference_selection import (
    InferenceCandidate,
    InferenceSelector,
    estimate_latency_seconds,
)


def test_mdns_accepts_server_uuid_txt_and_rejects_conflicting_ids():
    server_id = str(uuid.uuid4())
    record = dict(instance_name="KITT", server="node.local.", port=8443,
                  addresses=["192.168.100.51"],
                  properties={b"v": b"1", b"tls": b"1", b"uuid": server_id.encode()})
    server, error = parse_mdns_service_record(**record)
    assert error is None and server.server_id == server_id
    record["properties"][b"id"] = str(uuid.uuid4()).encode()
    server, error = parse_mdns_service_record(**record)
    assert server is None and "conflicting" in error


def test_mandatory_selection_math_and_conversation_affinity():
    cand_a = InferenceCandidate(
        name="srv-a",
        origin="https://a.lan:8443",
        server_id=str(uuid.uuid4()),
        trusted=True,
        has_credential=True,
        loaded_model="qwen4",
        model_fingerprint="fp-qwen4",
        context_window=65536,
        rtt_ms=3.0,
        estimated_wait_ms=4000.0,
        prefill_tps=1000.0,
        decode_tps=20.0,
        sample_age_ms=500.0,
        capacity=4,
        active=1,
    )
    cand_b = InferenceCandidate(
        name="srv-b",
        origin="https://b.lan:8443",
        server_id=str(uuid.uuid4()),
        trusted=True,
        has_credential=True,
        loaded_model="qwen4",
        model_fingerprint="fp-qwen4",
        context_window=65536,
        rtt_ms=8.0,
        estimated_wait_ms=0.0,
        prefill_tps=500.0,
        decode_tps=15.0,
        sample_age_ms=500.0,
        capacity=4,
        active=0,
    )

    est_a = estimate_latency_seconds(cand_a, new_tokens=1000, output_tokens=100)
    est_b = estimate_latency_seconds(cand_b, new_tokens=1000, output_tokens=100)
    assert est_a == pytest.approx(10.003, abs=1e-6)
    assert est_b == pytest.approx(8.674667, abs=1e-4)

    selector = InferenceSelector()
    # New independent task chooses B
    new_task = selector.select([cand_a, cand_b], auto_select=True, required_model="qwen4", required_fingerprint="fp-qwen4")
    assert new_task.selected is not None
    assert new_task.selected.name == "srv-b"

    # Active conversation owned by A stays on A
    existing = selector.select(
        [cand_a, cand_b],
        auto_select=True,
        active_owner_name="srv-a",
        required_model="qwen4",
        required_fingerprint="fp-qwen4",
    )
    assert existing.selected is not None
    assert existing.selected.name == "srv-a"
    assert existing.reason == "active_conversation_affinity"


def test_selection_security_pinned_fingerprint_staleness_and_reservation():
    selector = InferenceSelector()
    base = dict(
        server_id=str(uuid.uuid4()),
        trusted=True,
        has_credential=True,
        loaded_model="qwen4",
        model_fingerprint="fp-1",
        context_window=32768,
        capacity=1,
        active=0,
    )
    a = InferenceCandidate(name="a", origin="https://a.lan:8443", **base, allowed_workspaces=("/ws/ok",))
    b = InferenceCandidate(name="b", origin="https://b.lan:8443", **{**base, "model_fingerprint": "fp-other"})

    # Pinned unavailable never silently falls back
    pinned_fail = selector.select([a, b], pinned_name="a", auto_select=False, workspace_id="/ws/forbidden")
    assert pinned_fail.selected is None
    assert "workspace_forbidden" in pinned_fail.reason

    # Same model alias with different fingerprint is rejected
    fp_miss = selector.select([b], auto_select=True, required_model="qwen4", required_fingerprint="fp-1")
    assert fp_miss.selected is None

    # Zero TPS or stale sample returns None (no division by zero or stale win)
    stale = InferenceCandidate(name="s", origin="https://s.lan:8443", **base, prefill_tps=0.0, decode_tps=0.0)
    assert estimate_latency_seconds(stale) is None
    old = InferenceCandidate(name="o", origin="https://o.lan:8443", **base, prefill_tps=1000.0, decode_tps=50.0, sample_age_ms=120_000.0)
    assert estimate_latency_seconds(old) is None

    # Local capacity reservation blocks second concurrent selection when capacity=1
    first = selector.select([a], auto_select=True, workspace_id="/ws/ok", reserve_slot=True)
    assert first.selected is not None
    second = selector.select([a], auto_select=True, workspace_id="/ws/ok", reserve_slot=True)
    assert second.selected is None
    selector.release(a.origin)
    third = selector.select([a], auto_select=True, workspace_id="/ws/ok")
    assert third.selected is not None


def test_mdns_parsing_validation_collisions_and_ttl():
    sid = str(uuid.uuid4())
    boot1 = str(uuid.uuid4())
    boot2 = str(uuid.uuid4())

    assert not is_permitted_lan_address("169.254.169.254")
    assert not is_permitted_lan_address("127.0.0.1", allow_loopback=False)
    assert is_permitted_lan_address("192.168.1.40")
    assert is_permitted_lan_address("fe80::1%eth0")

    # Plain HTTP is limited to literal private addresses, never the advertised hostname.
    rec, err = parse_mdns_service_record(
        instance_name="gpu-1", server="gpu.local.", port=8443,
        addresses=["192.168.1.40"], properties={b"v": b"1", b"id": sid.encode(), b"tls": b"0"},
    )
    assert err is None and rec.origin_candidate == "http://192.168.1.40:8443"

    now = [100.0]

    def fake_browser(_service_type, listener):
        # Initial valid record
        listener.add_service({
            "name": "gpu-1", "server": "gpu1.local.", "port": 8443,
            "addresses": ["192.168.1.40"],
            "properties": {b"v": b"1", b"id": sid.encode(), b"tls": b"1", b"boot_id": boot1.encode()},
            "ttl": 60,
        })
        # Debounced duplicate within 0.25s is dropped
        listener.add_service({
            "name": "gpu-1", "server": "gpu1.local.", "port": 8443,
            "addresses": ["192.168.1.40"],
            "properties": {b"v": b"1", b"id": sid.encode(), b"tls": b"1", b"boot_id": boot1.encode()},
            "ttl": 60,
        })
        # Advance past debounce: IP change + boot_id restart
        now[0] += 1.0
        listener.add_service({
            "name": "gpu-1", "server": "gpu1.local.", "port": 8443,
            "addresses": ["192.168.1.41"],
            "properties": {b"v": b"1", b"id": sid.encode(), b"tls": b"1", b"boot_id": boot2.encode()},
            "ttl": 60,
        })
        # Advance and advertise same ID from a completely different host -> collision
        now[0] += 1.0
        listener.add_service({
            "name": "gpu-evil", "server": "evil.local.", "port": 8443,
            "addresses": ["192.168.1.99"],
            "properties": {b"v": b"1", b"id": sid.encode(), b"tls": b"1", b"boot_id": boot2.encode()},
            "ttl": 60,
        })

    res = discover_kitt_inference_servers(browser_factory=fake_browser, clock=lambda: now[0])
    assert len(res.servers) == 1
    srv = res.servers[0]
    assert srv.ip_changed is True
    assert srv.restarted is True
    assert srv.collision is True


def test_help_does_not_import_mdns_or_inference_discovery():
    code = (
        "import sys; "
        "from kitt.interface.cli.main import build_parser; "
        "build_parser(); "
        "assert 'zeroconf' not in sys.modules; "
        "assert 'kitt.adapters.providers.inference_discovery' not in sys.modules"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
