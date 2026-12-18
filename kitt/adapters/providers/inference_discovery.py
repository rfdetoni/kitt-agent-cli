"""Lazy DNS-SD mDNS discovery for _kitt-inference._tcp.local. servers."""
from __future__ import annotations

import ipaddress
import random
import threading
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

SERVICE_TYPE = "_kitt-inference._tcp.local."
_DEFAULT_MAX_CANDIDATES = 32
_DEFAULT_DEBOUNCE_SECONDS = 0.25
_DEFAULT_MAX_RETRIES = 2


def _is_valid_uuid(raw: str) -> bool:
    try:
        uuid.UUID(raw.strip())
        return True
    except ValueError:
        return False


def _decode_txt(properties: Optional[Dict[Any, Any]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not isinstance(properties, dict):
        return out
    for k, v in properties.items():
        key = k.decode("utf-8", "replace") if isinstance(k, (bytes, bytearray)) else str(k)
        if v is None:
            continue
        val = v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else str(v)
        out[key.strip()] = val.strip()
    return out


def is_permitted_lan_address(
    addr: str,
    *,
    allow_loopback: bool = False,
    allowed_cidrs: Sequence[str] = (),
) -> bool:
    """Validate discovered IP address against link/metadata/interface policy."""
    raw = (addr or "").split("%", 1)[0].strip()
    if not raw:
        return False
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if ip.is_unspecified or ip.is_multicast:
        return False
    # Never allow cloud metadata or IPv4 APIPA 169.254.0.0/16
    if isinstance(ip, ipaddress.IPv4Address) and ip.is_link_local:
        return False
    if str(ip).lower() in {"169.254.169.254", "fd00:ec2::254", "100.100.100.200"}:
        return False
    if ip.is_loopback:
        return allow_loopback
    if allowed_cidrs:
        for cidr in allowed_cidrs:
            try:
                net = ipaddress.ip_network(cidr, strict=False)
            except ValueError:
                continue
            if ip in net:
                return True
        return False
    # Default LAN scope: RFC1918 private IPv4 or IPv6 ULA / link-local
    return bool(ip.is_private or (isinstance(ip, ipaddress.IPv6Address) and ip.is_link_local))


@dataclass(frozen=True)
class DiscoveredInferenceServer:
    instance_name: str
    host: str
    port: int
    addresses: Tuple[str, ...]
    tls: bool
    version: str
    server_id: str
    boot_id: Optional[str]
    ttl_seconds: int
    origin_candidate: str
    discovered_at: float
    collision: bool = False
    ip_changed: bool = False
    restarted: bool = False


@dataclass(frozen=True)
class DiscoveryResult:
    servers: Tuple[DiscoveredInferenceServer, ...]
    diagnostics: Tuple[str, ...]
    used_mdns: bool


def _format_origin(host: str, port: int, *, tls: bool) -> str:
    scheme = "https" if tls else "http"
    clean = host.strip().rstrip(".")
    if ":" in clean and not clean.startswith("["):
        clean = f"[{clean}]"
    return f"{scheme}://{clean}:{port}"


def _valid_http_address(address: str, port: int, validate: Callable[[str], str]) -> bool:
    try:
        validate(_format_origin(address, port, tls=False))
        return True
    except ValueError:
        return False


def parse_mdns_service_record(
    *,
    instance_name: str,
    server: str,
    port: int,
    addresses: Iterable[str],
    properties: Optional[Dict[Any, Any]],
    ttl_seconds: int = 120,
    now: Optional[float] = None,
    allow_loopback: bool = False,
    allowed_cidrs: Sequence[str] = (),
) -> Tuple[Optional[DiscoveredInferenceServer], Optional[str]]:
    """Parse and validate an untrusted mDNS PTR/SRV/TXT advertisement."""
    if not isinstance(port, int) or not 1 <= port <= 65535:
        return None, f"{instance_name}: invalid SRV port {port!r}"
    txt = _decode_txt(properties)
    if txt.get("v") != "1":
        return None, f"{instance_name}: unsupported TXT version {txt.get('v')!r}"
    server_id = txt.get("uuid") or txt.get("id", "")
    if txt.get("uuid") and txt.get("id") and txt["uuid"] != txt["id"]:
        return None, f"{instance_name}: conflicting TXT server ids"
    if not _is_valid_uuid(server_id):
        return None, f"{instance_name}: missing/invalid TXT server id"
    if txt.get("tls") not in {"0", "1"}:
        return None, f"{instance_name}: invalid TLS advertisement (tls={txt.get('tls')!r})"
    tls = txt["tls"] == "1"

    valid_addrs = tuple(
        a for a in addresses
        if is_permitted_lan_address(a, allow_loopback=allow_loopback, allowed_cidrs=allowed_cidrs)
    )
    if not valid_addrs:
        return None, f"{instance_name}: no permitted LAN/link-local addresses"
    if not tls:
        from kitt.adapters.providers.endpoint_security import inference_endpoint_origin

        valid_addrs = tuple(a for a in valid_addrs if _valid_http_address(a, port, inference_endpoint_origin))
        if not valid_addrs:
            return None, f"{instance_name}: no permitted private HTTP address"

    clean_server = (server or "").strip().rstrip(".")
    if not clean_server:
        clean_server = valid_addrs[0]
    boot_id = txt.get("boot_id") if txt.get("boot_id") and _is_valid_uuid(txt["boot_id"]) else None
    ttl = max(1, int(ttl_seconds or 120))
    ts = now if now is not None else time.monotonic()

    return (
        DiscoveredInferenceServer(
            instance_name=instance_name,
            host=clean_server,
            port=port,
            addresses=valid_addrs,
            tls=tls,
            version="1",
            server_id=server_id.strip(),
            boot_id=boot_id,
            ttl_seconds=ttl,
            origin_candidate=_format_origin(clean_server if tls else valid_addrs[0], port, tls=tls),
            discovered_at=ts,
        ),
        None,
    )


class _DiscoveryAggregator:
    """Bounded, debounced aggregator detecting IP changes, restarts, and ID collisions."""

    def __init__(
        self,
        *,
        max_candidates: int = _DEFAULT_MAX_CANDIDATES,
        debounce_seconds: float = _DEFAULT_DEBOUNCE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._max_candidates = max(1, int(max_candidates))
        self._debounce = max(0.0, float(debounce_seconds))
        self._clock = clock
        self._lock = threading.Lock()
        self._by_id: Dict[str, DiscoveredInferenceServer] = {}
        self._last_seen: Dict[str, float] = {}
        self._diagnostics: List[str] = []

    def ingest(self, record: Optional[DiscoveredInferenceServer], diagnostic: Optional[str]) -> None:
        now = self._clock()
        with self._lock:
            if diagnostic:
                if len(self._diagnostics) < 64:
                    self._diagnostics.append(diagnostic)
                return
            if record is None:
                return
            prev_ts = self._last_seen.get(record.instance_name)
            if prev_ts is not None and (now - prev_ts) < self._debounce:
                return
            self._last_seen[record.instance_name] = now

            existing = self._by_id.get(record.server_id)
            if existing is None:
                if len(self._by_id) >= self._max_candidates:
                    if len(self._diagnostics) < 64:
                        self._diagnostics.append(f"candidate cap ({self._max_candidates}) reached; ignored {record.instance_name}")
                    return
                self._by_id[record.server_id] = record
                return

            # Same advertised server_id: distinguish restart (boot_id), IP change, or identity collision
            ip_changed = set(existing.addresses) != set(record.addresses)
            restarted = bool(
                existing.boot_id and record.boot_id and existing.boot_id != record.boot_id
            )
            collision = (
                existing.origin_candidate != record.origin_candidate
                and existing.host != record.host
                and existing.boot_id == record.boot_id
            )
            if collision and len(self._diagnostics) < 64:
                self._diagnostics.append(
                    f"server_id {record.server_id} advertised by multiple hosts: "
                    f"{existing.origin_candidate} vs {record.origin_candidate}"
                )
            self._by_id[record.server_id] = replace(
                record,
                collision=existing.collision or collision,
                ip_changed=existing.ip_changed or ip_changed,
                restarted=existing.restarted or restarted,
            )

    def results(self) -> Tuple[Tuple[DiscoveredInferenceServer, ...], Tuple[str, ...]]:
        now = self._clock()
        with self._lock:
            alive = [
                item
                for item in self._by_id.values()
                if (now - item.discovered_at) <= float(item.ttl_seconds)
            ]
            alive.sort(key=lambda item: (item.instance_name, item.origin_candidate))
            return tuple(alive), tuple(self._diagnostics)


def discover_kitt_inference_servers(
    *,
    timeout: float = 4.0,
    max_candidates: int = _DEFAULT_MAX_CANDIDATES,
    debounce_seconds: float = _DEFAULT_DEBOUNCE_SECONDS,
    max_retries: int = _DEFAULT_MAX_RETRIES,
    allow_loopback: bool = False,
    allowed_cidrs: Sequence[str] = (),
    browser_factory: Optional[Callable[[Any, Any], Any]] = None,
    clock: Callable[[], float] = time.monotonic,
) -> DiscoveryResult:
    """Discover _kitt-inference._tcp.local. servers lazily without sending credentials."""
    bounded_timeout = min(15.0, max(0.2, float(timeout)))
    aggregator = _DiscoveryAggregator(
        max_candidates=max_candidates,
        debounce_seconds=debounce_seconds,
        clock=clock,
    )

    if browser_factory is not None:
        class _InjectedListener:
            def add_service(self, info: Dict[str, Any]) -> None:
                rec, diag = parse_mdns_service_record(
                    instance_name=str(info.get("name") or ""),
                    server=str(info.get("server") or ""),
                    port=int(info.get("port") or 0),
                    addresses=info.get("addresses") or (),
                    properties=info.get("properties") or {},
                    ttl_seconds=int(info.get("ttl") or 120),
                    now=clock(),
                    allow_loopback=allow_loopback,
                    allowed_cidrs=allowed_cidrs,
                )
                aggregator.ingest(rec, diag)

            update_service = add_service

        browser_factory(SERVICE_TYPE, _InjectedListener())
        servers, diags = aggregator.results()
        return DiscoveryResult(servers=servers, diagnostics=diags, used_mdns=True)

    try:
        from zeroconf import ServiceBrowser, Zeroconf
    except ImportError:
        return DiscoveryResult(
            servers=(),
            diagnostics=(
                "zeroconf library is not installed in this Python environment; "
                "use direct URL onboarding (kitt inference add --url ...).",
            ),
            used_mdns=False,
        )

    last_error: Optional[str] = None
    attempts = max(1, int(max_retries) + 1)
    for attempt in range(attempts):
        zc = None
        browser = None
        try:
            zc = Zeroconf()

            class _Listener:
                def add_service(self, zc_inst, service_type: str, name: str) -> None:
                    info = zc_inst.get_service_info(service_type, name, timeout=1000)
                    if info is None:
                        return
                    addrs = info.parsed_addresses() if hasattr(info, "parsed_addresses") else ()
                    rec, diag = parse_mdns_service_record(
                        instance_name=name,
                        server=getattr(info, "server", "") or "",
                        port=int(getattr(info, "port", 0) or 0),
                        addresses=addrs,
                        properties=getattr(info, "properties", None),
                        ttl_seconds=int(getattr(info, "ttl", 120) or 120),
                        now=clock(),
                        allow_loopback=allow_loopback,
                        allowed_cidrs=allowed_cidrs,
                    )
                    aggregator.ingest(rec, diag)

                def update_service(self, zc_inst, service_type: str, name: str) -> None:
                    self.add_service(zc_inst, service_type, name)

                def remove_service(self, _zc_inst, _service_type: str, _name: str) -> None:
                    pass

            browser = ServiceBrowser(zc, SERVICE_TYPE, _Listener())
            time.sleep(bounded_timeout)
            servers, diags = aggregator.results()
            return DiscoveryResult(servers=servers, diagnostics=diags, used_mdns=True)
        except Exception as exc:
            last_error = f"mDNS discovery error (attempt {attempt + 1}/{attempts}): {exc}"
            if attempt + 1 < attempts:
                time.sleep(min(0.5, 0.08 * (2 ** attempt)) + random.uniform(0.0, 0.05))
        finally:
            if browser is not None:
                try:
                    browser.cancel()
                except Exception:
                    pass
            if zc is not None:
                try:
                    zc.close()
                except Exception:
                    pass

    servers, diags = aggregator.results()
    all_diags = tuple(diags) + ((last_error,) if last_error else ())
    return DiscoveryResult(servers=servers, diagnostics=all_diags, used_mdns=True)
