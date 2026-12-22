"""Explicit, bounded warm-prefix placement between authorized native KITT servers.

No prompt or state is sent on diagnostics; an execute requires confirmation of
the exact source prefix digest and a favourable measured transfer estimate.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import math
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from threading import Timer

from kitt.adapters.providers.backends.kitt_inference import KittInferenceAdapter
from kitt.adapters.providers.endpoint_security import inference_endpoint_origin, resolve_endpoint_credential
from kitt.adapters.providers.http_security import (
    secure_urlopen, TransportCancellation, cancellation_scope,
)
from kitt.domain.local_model import is_lan_ip

_META_CAP = 128 * 1024
_MAX_STATE = 8 * 1024 * 1024
_ABSOLUTE_STATE_CAP = 32 * 1024 * 1024
_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
_STATE_ROUTE = "/v1/kitt/state/"
_JSON_PROTOCOL = "kitt-state/1"
_BINARY_PROTOCOL = "kitt-state-binary/1"
_BINARY_MEDIA = "application/vnd.kitt.state-binary"
_BINARY_MAGIC = b"KITTSTB1"
_BINARY_HEADER = struct.Struct("<8sI")
_BINARY_META_CAP = 4096
_CACHE_HEADER = struct.Struct("<8s64sIQI")  # magic, layout, entry count, owner, token count
_CACHE_DIGEST_LEN = 64  # lower-case ASCII SHA-256
_PREFIX_DOMAIN = b"kitt-handoff-prefix/1\0"


class PlacementError(ValueError):
    """Safe diagnostic, never echoes remote payloads or keys."""


@dataclass(frozen=True)
class Peer:
    name: str
    origin: str
    server_id: str
    ca_file: str | None
    api_key: str = field(repr=False)


def _peer(entry, *, model, workspace, trust, auth) -> Peer:
    if not entry or entry.get("enabled") is not True:
        raise PlacementError("Server must be registered and enabled")
    if entry.get("allowed_models") and model not in entry["allowed_models"]:
        raise PlacementError("Model is not admitted by server registry")
    if entry.get("allowed_workspaces") and workspace not in entry["allowed_workspaces"]:
        raise PlacementError("Workspace is not admitted by server registry")
    try:
        origin = inference_endpoint_origin(entry["origin"])
        parsed = urllib.parse.urlsplit(origin)
        host = parsed.hostname or ""
        ip = ipaddress.ip_address(host)
        if "%" in host or not (ip.is_loopback or is_lan_ip(host)):
            raise ValueError
        if not ip.is_loopback and parsed.scheme != "https":
            raise ValueError
        if not entry.get("server_id"):
            raise ValueError
        key = resolve_endpoint_credential(auth, "kitt-inference", origin,
                                          credential_ref=entry.get("credential_ref"), policy=trust)
        if not isinstance(key, str) or len(key) < 32 or not all(33 <= ord(c) <= 126 for c in key):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise PlacementError("Require pinned server identity, trusted literal local endpoint, HTTPS on LAN and origin-bound admin credential") from None
    except Exception:
        raise PlacementError("Server trust or credential verification failed") from None
    return Peer(entry["name"], origin, entry["server_id"], entry.get("ca_file"), key)


class PlacementTransport:
    """Direct bounded HTTP, no redirects, ambient proxies, or retries."""
    def __init__(self):
        self._adapter = KittInferenceAdapter()

    def request(self, peer, path, *, body=None, max_bytes=_META_CAP):
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = _json_bytes(body)
            if len(data) > max_bytes:
                raise PlacementError("Placement request exceeds negotiated bound")
        return self._request(peer, path, headers, data, max_bytes, _read_json)

    def export_binary(self, peer, body, metadata, count):
        bound = _BINARY_HEADER.size + _BINARY_META_CAP + metadata["state_bytes"]
        return self._request(peer, _STATE_ROUTE + "export-binary",
                             {"Accept": _BINARY_MEDIA, "Content-Type": "application/json", "Connection": "close"},
                             _json_bytes(body), bound, lambda r: _read_binary(r, metadata, count))

    def import_binary(self, peer, metadata, raw):
        meta = _json_bytes(metadata)
        if not 1 <= len(meta) <= _BINARY_META_CAP or len(raw) != metadata["state_bytes"]:
            raise PlacementError("Invalid binary placement request length")
        header = _BINARY_HEADER.pack(_BINARY_MAGIC, len(meta))
        length = len(header) + len(meta) + len(raw)
        headers = {"Accept": "application/json", "Content-Type": _BINARY_MEDIA,
                   "Content-Length": str(length), "Connection": "close"}
        # An iterable with an explicit Content-Length avoids concatenating a
        # second state-sized buffer and never uses chunked transfer encoding.
        result = self._request(peer, _STATE_ROUTE + "import-binary", headers,
                               (header, meta, raw), _META_CAP, _read_json)
        return result, length

    def _request(self, peer, path, headers, data, max_bytes, read):
        # All paths are fixed literals at call sites, never server supplied.
        req = urllib.request.Request(peer.origin + path, data=data,
                                     headers={**headers, "Authorization": f"Bearer {peer.api_key}"})
        timeout = (180 if path.endswith(("/state/prefill", "/state/decode"))
                   else 120 if path.startswith((_STATE_ROUTE + "export", _STATE_ROUTE + "import")) else 15)
        cancellation = TransportCancellation(allow_connection_replay=False)
        deadline = Timer(timeout, cancellation.cancel)
        deadline.daemon = True
        try:
            # Bound the whole exchange, including slow-drip bodies. A timed-out
            # mutation may already have applied; never replay it implicitly.
            deadline.start()
            with cancellation_scope(cancellation):
                with secure_urlopen(req, timeout=timeout, context=self._adapter._ssl_context(peer.origin, peer.ca_file),
                                    max_body_bytes=max_bytes, local_only=True) as response:
                    result = read(response)
                    cancellation.check()
                    return result
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError):
                with suppress(OSError):
                    exc.close()
            # In particular, never render an error returned by an import or
            # export endpoint, which might contain portions of opaque state.
            raise PlacementError(f"{peer.name}: native placement request failed ({path})") from None
        finally:
            deadline.cancel()


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _read_json(response):
    result = json.loads(response.read())
    if not isinstance(result, dict):
        raise ValueError
    return result


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _read_binary(response, expected, count):
    headers = response.headers
    lengths = headers.get_all("Content-Length", [])
    if (headers.get_all("Content-Type") != [_BINARY_MEDIA] or len(lengths) != 1
            or re.fullmatch(r"[1-9][0-9]{0,8}", lengths[0]) is None
            or headers.get_all("Transfer-Encoding") or headers.get_all("Content-Encoding")):
        raise ValueError
    length = int(lengths[0])
    state_bytes = expected["state_bytes"]
    if not _BINARY_HEADER.size + 1 <= length - state_bytes <= _BINARY_HEADER.size + _BINARY_META_CAP:
        raise ValueError
    magic, meta_size = _BINARY_HEADER.unpack(response.read(_BINARY_HEADER.size))
    if magic != _BINARY_MAGIC or meta_size != length - _BINARY_HEADER.size - state_bytes:
        raise ValueError
    meta = json.loads(response.read(meta_size).decode("utf-8"), object_pairs_hook=_unique_object)
    if meta != expected or type(meta["state_bytes"]) is not int:
        raise ValueError
    raw = response.read(state_bytes)
    end_ids = _CACHE_HEADER.size + count * 4
    if len(raw) != state_bytes or len(raw) < end_ids + _CACHE_DIGEST_LEN or response.read(1):
        raise ValueError
    cache = memoryview(raw)
    if (_CACHE_HEADER.unpack_from(cache) != (b"KITTPC02", expected["layout_fingerprint"].encode("ascii"), 1, 0, count)
            or hashlib.sha256(cache[:-_CACHE_DIGEST_LEN]).hexdigest().encode("ascii") != cache[-_CACHE_DIGEST_LEN:]):
        raise ValueError
    # Bind the raw bytes to the authorized prefix before sending them to the
    # target. The target still validates the entire state layout before commit.
    prefix = hashlib.sha256(_PREFIX_DOMAIN + struct.pack("<Q", count))
    prefix.update(cache[_CACHE_HEADER.size:end_ids])
    if prefix.hexdigest() != expected["prefix_sha256"]:
        raise ValueError
    return raw, length


def _hex(value):
    return isinstance(value, str) and bool(_SHA256.fullmatch(value))


def _positive(value):
    return type(value) is int and value > 0


def _number(value):
    return type(value) in (float, int) and 1e-6 <= value <= 1e12 and math.isfinite(value)


def _capability(transport, peer, model):
    props = transport.request(peer, "/props")
    fp = props.get("model_fingerprint")
    boot = props.get("boot_id")
    if (props.get("provider") != "kitt-inference" or props.get("api_version") != 1
            or props.get("server_id") != peer.server_id or not isinstance(boot, str) or not boot
            or props.get("loaded_model") != model or not isinstance(fp, str) or not fp or len(fp) > 128):
        raise PlacementError("Resident model or pinned server identity not verified")
    oecp = transport.request(peer, "/v1/oecp/capabilities")
    models = oecp.get("models")
    engine = oecp.get("engine")
    if (oecp.get("oecp_version") != "1.0" or not isinstance(models, list)
            or not isinstance(engine, dict) or engine.get("server_id") != peer.server_id
            or engine.get("boot_id") != boot):
        raise PlacementError("Native discovery contract unavailable")
    matching = [item for item in models if isinstance(item, dict) and item.get("model_id") == model]
    if len(matching) != 1 or matching[0].get("model_fingerprint") != fp:
        raise PlacementError("Native discovery disagrees with resident model fingerprint")
    cap = matching[0].get("kitt_state_handoff")
    window = props.get("context_window")
    if (not isinstance(cap, dict) or cap.get("protocol") != _JSON_PROTOCOL
            or cap.get("owner") != "admin" or not _hex(cap.get("layout_fingerprint"))
            or not _positive(cap.get("max_state_bytes")) or not _positive(window)
            or window > 1_000_000_000 or type(cap.get("slots")) is not int or cap["slots"] != 1):
        raise PlacementError("Native warm-prefix state handoff unavailable or incompatible")
    if cap.get("binary_transport") == _BINARY_PROTOCOL and not _positive(cap.get("max_binary_state_bytes")):
        raise PlacementError("Binary state handoff capability has an invalid transfer bound")
    return fp, boot, cap, window


def _validate_descriptor(result, identity):
    fp, _, cap, window = identity
    if (result.get("model_fingerprint") != fp or result.get("layout_fingerprint") != cap["layout_fingerprint"]
            or not _hex(result.get("prefix_sha256")) or not _positive(result.get("tokens"))
            or result["tokens"] > window or not _positive(result.get("state_bytes"))):
        raise PlacementError("Source prefix descriptor invalid")
    return {key: result[key] for key in ("layout_fingerprint", "prefix_sha256", "tokens", "state_bytes")}



def _descriptor(transport, peer, identity, model, transport_field):
    return _validate_descriptor(transport.request(peer, "/v1/kitt/state/descriptor", body={
        "model": model, "model_fingerprint": identity[0], "slot": 0, **transport_field,
    }), identity)


def _token_input(raw):
    if not isinstance(raw, dict) or set(raw) != {"tokens", "anchor"}:
        raise PlacementError("Expected exactly tokens and anchor")
    tokens, anchor = raw["tokens"], raw["anchor"]
    valid = lambda value: type(value) is int and 0 <= value <= 0xffffffff
    if (not isinstance(tokens, list) or not 1 <= len(tokens) <= 8192
            or not valid(anchor) or not all(valid(token) for token in tokens)):
        raise PlacementError("Token input is not a bounded u32 prefix and anchor")
    digest = hashlib.sha256(_PREFIX_DOMAIN + struct.pack("<Q", len(tokens)))
    for token in tokens:
        digest.update(struct.pack("<I", token))
    return tokens, anchor, digest.hexdigest()


def _prefill_speed(transport, peer, identity, measured=None):
    st = transport.request(peer, "/v1/status")
    if st.get("server_id") != peer.server_id or st.get("boot_id") != identity[1]:
        raise PlacementError("Server identity/boot changed during placement")
    speed, age = st.get("prefill_tps"), st.get("sample_age_ms")
    ready = (st.get("state") or st.get("status")) == "ready"
    if not ready:
        return None, None, False
    if measured is not None:
        return measured, "operator_calibration", True
    if _number(speed) and type(age) in (int, float) and 0 <= age <= 60_000:
        return speed, "server_sample", True
    return None, None, True


def _state_transport(src, dst, cap):
    json_limit = min(src["max_state_bytes"], dst["max_state_bytes"], cap)
    if src.get("binary_transport") == dst.get("binary_transport") == _BINARY_PROTOCOL:
        binary_limit = min(src["max_binary_state_bytes"], dst["max_binary_state_bytes"], cap)
        if binary_limit >= json_limit:
            return _BINARY_PROTOCOL, binary_limit
    return _JSON_PROTOCOL, json_limit


def _binary_metadata(model, fingerprint, desc):
    return {"model": model, "model_fingerprint": fingerprint, **{
        key: desc[key] for key in ("layout_fingerprint", "prefix_sha256", "state_bytes")
    }}


def _relay_leg_bytes(desc, model, fingerprint, protocol):
    size = desc["state_bytes"]
    if protocol != _BINARY_PROTOCOL:
        return 4 * ((size + 2) // 3)
    length = len(_json_bytes(_binary_metadata(model, fingerprint, desc)))
    if length > _BINARY_META_CAP:
        raise PlacementError("Binary placement metadata exceeds envelope bound")
    return _BINARY_HEADER.size + length + size


def place_prefix(*, registry, trust, auth, source, target, model, workspace,
                 link_mbps, overhead_ms, execute=False, prefix_sha256=None, transport=None,
                 token_request=None, prefill=False, generate=0, max_state_bytes=_MAX_STATE,
                 source_prefill_tps=None, target_prefill_tps=None):
    """Inspect explicit peers, optionally prefill raw tokens and decode on target.

    Model/owner/layout compatibility and measured advantage are mandatory.
    Raw decode is available only if the caller requests it and provides exact
    token IDs. It is not a transparent chat or sampling implementation.
    """
    if not _number(link_mbps) or not _number(overhead_ms):
        raise PlacementError("Positive finite measured link Mbps and end-to-end overhead ms required")
    if any(value is not None and not _number(value) for value in (source_prefill_tps, target_prefill_tps)):
        raise PlacementError("Explicit measured prefill rates must be positive and finite")
    if not model or (prefix_sha256 is not None and not _hex(prefix_sha256)) or (execute and not prefix_sha256):
        raise PlacementError("Model required; execution also requires exact prefix SHA-256 from diagnostic")
    if type(generate) is not int or not 0 <= generate <= 256 or (generate or prefill) and token_request is None:
        raise PlacementError("Raw prefill/decode requires explicit tokens and anchor; decode limit is 256")
    if type(max_state_bytes) is not int or not 1 <= max_state_bytes <= _ABSOLUTE_STATE_CAP:
        raise PlacementError("Invalid client state transfer bound")
    token_input = _token_input(token_request) if token_request is not None else None
    if token_input and prefix_sha256 and prefix_sha256 != token_input[2]:
        raise PlacementError("Explicit token input does not match confirmed prefix fingerprint")
    workspace = str(Path(workspace).resolve())
    left = _peer(registry.get_server(source), model=model, workspace=workspace, trust=trust, auth=auth)
    right = _peer(registry.get_server(target), model=model, workspace=workspace, trust=trust, auth=auth)
    if left.origin == right.origin or left.server_id == right.server_id:
        raise PlacementError("Placement requires two distinct pinned servers")
    wire = transport or PlacementTransport()
    src = _capability(wire, left, model)
    dst = _capability(wire, right, model)
    if src[0] != dst[0] or src[2]["layout_fingerprint"] != dst[2]["layout_fingerprint"]:
        raise PlacementError("Model or native state layout mismatch")
    if prefill and src[2].get("raw_prefill") is not True:
        raise PlacementError("Source does not advertise native raw-token prefill")
    if generate and (dst[2].get("raw_decode") is not True
                     or not _positive(dst[2].get("max_decode_tokens"))
                     or generate > dst[2]["max_decode_tokens"]):
        raise PlacementError("Target does not advertise native raw-token decode")
    protocol, limit = _state_transport(src[2], dst[2], max_state_bytes)
    binary = protocol == _BINARY_PROTOCOL
    transport_field = {"transport": protocol} if binary else {}
    target_speed, target_rate_source, target_ready = _prefill_speed(wire, right, dst, target_prefill_tps)
    source_speed, source_rate_source, source_ready = _prefill_speed(wire, left, src, source_prefill_tps)
    if not source_ready or not target_ready:
        raise PlacementError("Both registered peers must report ready before placement")
    if not prefill:
        source_speed, source_rate_source = None, None
    if prefill:
        tokens, anchor, digest = token_input
        if (not _positive(src[2].get("max_prefill_tokens")) or len(tokens) > src[2]["max_prefill_tokens"]
                or len(tokens) >= src[3] or len(tokens) + 1 + generate > dst[3]):
            raise PlacementError("Token prefix and decode reserve exceed negotiated context")
        # No descriptor yet: use the negotiated upper bound, never assume an
        # unmeasured state size or zero source prefill cost to justify the split.
        count, size = len(tokens), limit
        desc = {"layout_fingerprint": src[2]["layout_fingerprint"], "prefix_sha256": digest,
                "tokens": count, "state_bytes": size}
    else:
        desc = _descriptor(wire, left, src, model, transport_field)
        count, size = desc["tokens"], desc["state_bytes"]
        if token_input and (count != len(token_input[0]) or desc["prefix_sha256"] != token_input[2]):
            raise PlacementError("Existing state does not match explicit token input")
    if count + (1 + generate if generate else 0) > dst[3] or size > limit:
        raise PlacementError("State exceeds negotiated target context/transfer bound")
    if prefix_sha256 and prefix_sha256 != desc["prefix_sha256"]:
        raise PlacementError("Source prefix changed; repeat diagnostics")
    replay = count / target_speed if target_speed else None
    source_prefill = (count + 1) / source_speed if source_speed else None
    seconds_per_byte = 8 / (link_mbps * 1_000_000)
    leg_bytes = _relay_leg_bytes(desc, model, src[0], protocol)
    transfer = 2 * leg_bytes * seconds_per_byte + overhead_ms / 1000
    total = None if prefill and source_prefill is None else transfer + (source_prefill or 0.0)
    beneficial = replay is not None and total is not None and total < 0.9 * replay
    result = {"source": left.name, "target": right.name, "model": model,
              "prefix_sha256": desc["prefix_sha256"], "tokens": count, "state_bytes": size,
              "state_size_is_upper_bound": prefill, "state_transport": protocol,
              "estimated_relay_payload_bytes": 2 * leg_bytes,
              "estimated_target_replay_seconds": replay, "estimated_transfer_seconds": transfer,
              "estimated_source_prefill_seconds": source_prefill,
              "target_prefill_rate_source": target_rate_source, "source_prefill_rate_source": source_rate_source,
              "decision": "transfer" if beneficial else "replay_locally",
              "transferred": False, "cache_hit_verified": False, "reference_parity_verified": False}
    if not execute or not beneficial:
        return result
    # Re-check both live identities; never import into a newly-loaded model.
    if _capability(wire, left, model) != src or _capability(wire, right, model) != dst:
        raise PlacementError("Server identity, model, or capability changed after diagnostic")
    spent = 0.0
    if prefill:
        tokens, anchor, digest = token_input
        started = time.monotonic()
        desc = _validate_descriptor(wire.request(left, "/v1/kitt/state/prefill", body={
            "model": model, "model_fingerprint": src[0], "slot": 0,
            "layout_fingerprint": desc["layout_fingerprint"], "tokens": tokens, "anchor": anchor, **transport_field,
        }), src)
        if desc["prefix_sha256"] != digest or desc["tokens"] != count or desc["state_bytes"] > limit:
            raise PlacementError("Source prefill state does not match explicit prefix/bound")
        size = desc["state_bytes"]
        spent = time.monotonic() - started
        leg_bytes = _relay_leg_bytes(desc, model, src[0], protocol)
        transfer = 2 * leg_bytes * seconds_per_byte + overhead_ms / 1000
        result.update(state_bytes=size, state_size_is_upper_bound=False,
                      observed_source_prefill_seconds=spent, estimated_transfer_seconds=transfer,
                      estimated_relay_payload_bytes=2 * leg_bytes)
        if spent + transfer >= 0.9 * replay:
            result["decision"] = "replay_locally"
            return result
    body = {"model": model, "model_fingerprint": src[0], "slot": 0,
            "layout_fingerprint": desc["layout_fingerprint"], "prefix_sha256": desc["prefix_sha256"]}
    started = time.monotonic()
    if binary:
        metadata = _binary_metadata(model, src[0], desc)
        raw, export_bytes = wire.export_binary(left, body, metadata, count)
    else:
        bound = leg_bytes + _META_CAP
        exported = wire.request(left, _STATE_ROUTE + "export", body=body, max_bytes=bound)
        if _validate_descriptor(exported, src) != desc:
            raise PlacementError("Export descriptor no longer matches chosen state")
        encoded = exported.get("state")
        del exported
        try:
            if not isinstance(encoded, str) or len(encoded) != leg_bytes or len(base64.b64decode(encoded, validate=True)) != size:
                raise ValueError
        except (ValueError, TypeError):
            raise PlacementError("Exported state encoding or length invalid") from None
        export_bytes = len(encoded)
    result["observed_export_seconds"] = time.monotonic() - started
    if _capability(wire, right, model) != dst:
        raise PlacementError("Target changed before state import")
    import_started = time.monotonic()
    if spent + import_started - started + leg_bytes * seconds_per_byte >= 0.9 * replay:
        # The actual export took longer than planned. Do not mutate the target
        # once even the optimistic remaining wire estimate is too expensive.
        result["decision"] = "replay_locally"
        return result
    if binary:
        imported, import_bytes = wire.import_binary(right, metadata, raw)
        del raw
    else:
        imported = wire.request(right, _STATE_ROUTE + "import", body={
            "model": model, "model_fingerprint": dst[0],
            "layout_fingerprint": desc["layout_fingerprint"], "prefix_sha256": desc["prefix_sha256"],
            "state": encoded,
        }, max_bytes=bound)
        import_bytes = len(encoded)
        del encoded
    if (not _positive(imported.get("imported_tokens")) or imported["imported_tokens"] != count
            or imported.get("model_fingerprint") != dst[0]
            or imported.get("layout_fingerprint") != desc["layout_fingerprint"]
            or imported.get("prefix_sha256") != desc["prefix_sha256"]):
        raise PlacementError("Target did not acknowledge the exact imported prefix")
    finished = time.monotonic()
    elapsed = finished - started
    relay_bytes = export_bytes + import_bytes
    result.update(transferred=True, observed_transfer_seconds=elapsed, observed_relay_payload_bytes=relay_bytes,
                  observed_import_seconds=finished - import_started,
                  observed_relay_payload_mbps=relay_bytes * 8 / elapsed / 1_000_000 if elapsed > 0 else None)
    if generate:
        tokens, anchor, _ = token_input
        started = time.monotonic()
        decoded = wire.request(right, "/v1/kitt/state/decode", body={
            "model": model, "model_fingerprint": dst[0], "slot": 0,
            "layout_fingerprint": desc["layout_fingerprint"], "prefix_sha256": desc["prefix_sha256"],
            "tokens": tokens, "anchor": anchor, "max_tokens": generate,
        })
        ids = decoded.get("token_ids")
        if (decoded.get("model_fingerprint") != dst[0] or decoded.get("layout_fingerprint") != desc["layout_fingerprint"]
                or not _positive(decoded.get("cached_tokens")) or decoded["cached_tokens"] != count
                or not _positive(decoded.get("prompt_tokens")) or decoded["prompt_tokens"] != count + 1
                or not isinstance(ids, list) or not 1 <= len(ids) <= generate
                or not all(type(i) is int and 0 <= i <= 0xffffffff for i in ids)
                or (decoded.get("text") is not None and not isinstance(decoded["text"], str))
                or decoded.get("finish_reason") not in ("eos", "length")
                or (decoded.get("finish_reason") == "length" and len(ids) != generate)):
            raise PlacementError("Raw generation did not verify exact reuse/response contract")
        result.update(cache_hit_verified=True, observed_decode_seconds=time.monotonic() - started,
                      generated_token_count=len(ids), token_ids=ids, text=decoded.get("text"),
                      finish_reason=decoded.get("finish_reason"))
    return result
