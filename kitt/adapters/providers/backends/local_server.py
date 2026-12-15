"""llama.cpp / LM Studio local-server details (adapter layer only).

Everything server-specific for the F2 local-first phase lives here and in
``llamacpp.py``: ``GET /props`` discovery, ``cache_prompt``/``id_slot``
slot pinning, ``POST /tokenize`` exact counting and LM Studio's native
``/api/v0/models`` context lengths. Domain/application only ever see the
neutral signals (``supports_grammar``, ``conversation_key``, an exact
token counter callable); none of these names cross that boundary.

Fail-safe contract: every probe is best-effort. A missing/garbled
endpoint, a timeout or an unexpected shape yields ``None`` and the caller
keeps its previous behaviour (text/schema route, heuristic counting, no
slot fields). Probes only ever target the endpoint the profile already
points at, are cached (positive and negative, bounded), and use short
timeouts so a dead local server cannot stall a turn.

Route preference (documented decision): when llama.cpp is positively
identified, grammar-constrained decoding is preferred over
``response_format`` JSON Schema. llama.cpp converts JSON Schema to a
grammar server-side anyway, so the schema route adds a converter whose
quirks vary by build; the GBNF we generate from the same envelope schema
is deterministic and host-validated identically either way. Schema stays
the route for Ollama/LM Studio/vLLM and generic JSON-capable servers.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import urllib.request
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, Optional, Tuple

from kitt.adapters.providers.http_security import secure_urlopen
from kitt.domain.providers import ModelDescriptor

DEFAULT_LLAMACPP_URL = "http://localhost:8080"

_PROBE_TIMEOUT_SECONDS = 1.0
_TOKENIZE_TIMEOUT_SECONDS = 1.5
_POSITIVE_TTL_SECONDS = 300.0
_NEGATIVE_TTL_SECONDS = 60.0
_MAX_PROBE_CACHE = 32
_MAX_TOKENIZE_CACHE = 128
_MAX_TOKENIZE_CHARS = 2_000_000
# How long a conversation keeps its slot reserved after a request ends.
# Covers tool execution and a pending approval between rounds; after it
# expires the assignment is still remembered and only becomes evictable
# under slot pressure from other conversations.
SLOT_HOLD_SECONDS = 1800.0
_MAX_SLOT_ENDPOINTS = 8
_MAX_SLOT_CONVERSATIONS = 64


def server_root(base_url: Optional[str], default: str = DEFAULT_LLAMACPP_URL) -> str:
    """Strip OpenAI-compat suffixes so native endpoints hang off the root."""
    base = (base_url or default).strip().rstrip("/")
    if base and not base.startswith(("http://", "https://")):
        base = f"http://{base}"
    for suffix in ("/v1/chat/completions", "/chat/completions", "/v1", "/v1beta"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return base.rstrip("/")


def _positive_int(value: Any) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


@dataclass(frozen=True)
class LlamaCppProps:
    """Validated subset of ``GET /props`` (defensive across builds)."""

    context_window: Optional[int]  # per-slot n_ctx actually allocated
    total_slots: Optional[int]
    model_id: Optional[str]
    has_chat_template: bool
    modalities: Tuple[str, ...] = ()
    quantization: Optional[str] = None


def parse_llamacpp_props(data: Any) -> Optional[LlamaCppProps]:
    """Parse /props, or ``None`` when the shape is not llama.cpp's.

    Real shapes seen across builds: ``default_generation_settings.n_ctx``
    (per-slot context), top-level ``total_slots``, ``model_path`` /
    ``model_alias``, ``chat_template``, ``modalities``. A generic JSON
    object that merely mentions one of these keys is not enough: we
    require the generation-settings block plus a second llama.cpp marker
    before promoting any capability.
    """
    if not isinstance(data, dict):
        return None
    settings = data.get("default_generation_settings")
    if not isinstance(settings, dict):
        return None
    total_slots = (
        _positive_int(data.get("total_slots"))
        or _positive_int(data.get("n_slots"))
        or _positive_int(settings.get("n_slots"))
    )
    if total_slots is None and isinstance(data.get("slots"), list) and data["slots"]:
        total_slots = len(data["slots"])
    model_path = data.get("model_path") if isinstance(data.get("model_path"), str) else ""
    model_alias = data.get("model_alias") if isinstance(data.get("model_alias"), str) else ""
    has_template = isinstance(data.get("chat_template"), str) and bool(data["chat_template"])
    markers = sum(bool(x) for x in (
        total_slots, model_path, model_alias, has_template,
        "endpoint_slots" in data, "endpoint_props" in data,
        isinstance(data.get("modalities"), dict),
    ))
    if markers < 1:
        return None
    params = settings.get("params") if isinstance(settings.get("params"), dict) else {}
    context_window = (
        _positive_int(settings.get("n_ctx"))
        or _positive_int(data.get("n_ctx"))
        or _positive_int(params.get("n_ctx"))
    )
    model_id = model_alias or None
    if not model_id and model_path:
        model_id = model_path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or None
    # Quantization is not a /props field; the GGUF file name carries it
    # (e.g. qwen3-8b-Q4_K_M.gguf). Absent a match it stays unknown and
    # calibration keys degrade to model-only.
    quant_match = re.search(
        r"(?i)\b(Q\d+(?:_[A-Z0-9]+)*|IQ\d+_[A-Z0-9]+|F16|BF16|F32)\b",
        model_path or model_alias,
    )
    modalities_raw = data.get("modalities")
    modalities = tuple(
        str(k) for k, v in modalities_raw.items() if v
    ) if isinstance(modalities_raw, dict) else ()
    return LlamaCppProps(
        context_window=context_window,
        total_slots=total_slots,
        model_id=model_id,
        has_chat_template=has_template,
        modalities=modalities,
        quantization=quant_match.group(1).upper() if quant_match else None,
    )


def descriptor_from_props(
    props: LlamaCppProps, *, provider_id: str = "llamacpp",
    model_id: Optional[str] = None,
) -> ModelDescriptor:
    """Descriptor with the same interface as Ollama's /api/show parse."""
    mid = model_id or props.model_id or "llamacpp-model"
    return ModelDescriptor(
        provider_id=provider_id,
        id=mid,
        name=mid,
        context_window=props.context_window,
        # Tool calling depends on the chat template, which /props does not
        # certify; stay conservative and let grammar carry the action
        # envelope unless discovery/config explicitly enables tools.
        supports_tools=False,
        supports_json=True,     # response_format json_schema accepted
        supports_grammar=True,  # native GBNF field; preferred (see header)
        quantization=props.quantization,
        capabilities=tuple(
            ["completion", "grammar", "json"]
            + (["vision"] if "vision" in props.modalities else [])
        ),
        raw_metadata={
            "total_slots": props.total_slots,
            "has_chat_template": props.has_chat_template,
            "modalities": list(props.modalities),
        },
    )


def enrich_descriptor_with_props(
    descriptor: ModelDescriptor, props: LlamaCppProps,
) -> ModelDescriptor:
    """Merge validated /props facts into a /v1/models descriptor."""
    return replace(
        descriptor,
        context_window=props.context_window or descriptor.context_window,
        supports_json=True,
        supports_grammar=True,
        quantization=props.quantization or descriptor.quantization,
        raw_metadata={
            **dict(descriptor.raw_metadata or {}),
            "total_slots": props.total_slots,
            "has_chat_template": props.has_chat_template,
            "modalities": list(props.modalities),
        },
    )


# --- bounded probe cache ------------------------------------------------------
# Keyed by (server root, credential fingerprint): a server that starts
# later is re-probed after the negative TTL, and a changed slot count is
# picked up after the positive TTL. Credentials never enter the key raw.

_PROBE_LOCK = threading.Lock()
_PROBE_CACHE: Dict[Tuple[str, str], Tuple[float, Optional[LlamaCppProps]]] = {}


def _credential_fingerprint(api_key: Optional[str]) -> str:
    if not api_key:
        return ""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def _headers(api_key: Optional[str]) -> Dict[str, str]:
    headers = {"User-Agent": "Kitt-Agent-CLI"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def probe_llamacpp(
    base_url: Optional[str], api_key: Optional[str] = None,
    timeout: float = _PROBE_TIMEOUT_SECONDS, *, force: bool = False,
) -> Optional[LlamaCppProps]:
    """Cached, fail-safe ``GET /props``. ``None`` = not (proven) llama.cpp."""
    root = server_root(base_url)
    key = (root, _credential_fingerprint(api_key))
    now = time.monotonic()
    if not force:
        with _PROBE_LOCK:
            cached = _PROBE_CACHE.get(key)
            if cached is not None:
                expires, props = cached
                if now < expires:
                    return props
    props: Optional[LlamaCppProps] = None
    try:
        req = urllib.request.Request(f"{root}/props", headers=_headers(api_key))
        with secure_urlopen(req, timeout=max(0.1, min(timeout, 5.0))) as resp:
            raw = resp.read(1_000_001)
        if len(raw) <= 1_000_000:
            props = parse_llamacpp_props(json.loads(raw.decode("utf-8")))
    except Exception:
        props = None  # fail-safe: no promotion, no error surfaces
    ttl = _POSITIVE_TTL_SECONDS if props is not None else _NEGATIVE_TTL_SECONDS
    with _PROBE_LOCK:
        if len(_PROBE_CACHE) >= _MAX_PROBE_CACHE and key not in _PROBE_CACHE:
            _PROBE_CACHE.pop(next(iter(_PROBE_CACHE)))
        _PROBE_CACHE[key] = (now + ttl, props)
    return props


def clear_probe_cache() -> None:
    """Test/operator reset for probe, tokenize and slot state."""
    with _PROBE_LOCK:
        _PROBE_CACHE.clear()
    with _TOKENIZE_LOCK:
        _TOKENIZE_CACHE.clear()
        _TOKENIZE_UNAVAILABLE.clear()
    with _SLOT_LOCK:
        _SLOT_ENDPOINTS.clear()


# --- slot pinning -------------------------------------------------------------
# Process-global (clients/adapters are rebuilt per turn) and bounded.
# Assignment: preferred slot = hash(conversation) mod n_slots, probing
# forward past slots owned by pinned/held conversations, so two
# alternating conversations keep distinct slots whenever capacity allows
# even on a hash collision. With one slot (or all slots pinned) the
# preferred slot is shared: the server evicts KV and re-prefills, which
# degrades cost, never correctness. Without a discovered slot count we
# send no id_slot at all and let the server pick (cache_prompt still
# reuses the longest matching prefix in whichever slot it chooses).

@dataclass
class _SlotEntry:
    slot: int
    active: int = 0          # in-flight requests (refcount)
    holds: int = 0           # explicit approval/turn holds (refcount)
    hold_until: float = 0.0  # post-request reservation deadline
    last_used: int = 0

    def pinned(self, now: float) -> bool:
        return self.active > 0 or self.holds > 0 or now < self.hold_until


_SLOT_LOCK = threading.Lock()
_SLOT_ENDPOINTS: Dict[str, Dict[str, _SlotEntry]] = {}
_SLOT_CLOCK = [0]


class SlotLease:
    """One in-flight request's slot; release extends the reservation."""

    def __init__(self, endpoint: str, conversation_key: str, slot: int):
        self.endpoint = endpoint
        self.conversation_key = conversation_key
        self.slot = slot
        self._released = False

    def release(self, hold_seconds: float = SLOT_HOLD_SECONDS) -> None:
        if self._released:
            return
        self._released = True
        now = time.monotonic()
        with _SLOT_LOCK:
            entry = _SLOT_ENDPOINTS.get(self.endpoint, {}).get(self.conversation_key)
            if entry is not None and entry.slot == self.slot:
                entry.active = max(0, entry.active - 1)
                entry.hold_until = max(entry.hold_until, now + max(0.0, hold_seconds))

    def __enter__(self) -> "SlotLease":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()


def _preferred_slot(conversation_key: str, total_slots: int) -> int:
    digest = hashlib.sha256(conversation_key.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % total_slots


def _assign_locked(
    entries: Dict[str, _SlotEntry], conversation_key: str,
    total_slots: int, now: float,
) -> _SlotEntry:
    _SLOT_CLOCK[0] += 1
    existing = entries.get(conversation_key)
    if existing is not None and existing.slot < total_slots:
        existing.last_used = _SLOT_CLOCK[0]
        return existing
    preferred = _preferred_slot(conversation_key, total_slots)
    owned = {
        entry.slot for key, entry in entries.items()
        if key != conversation_key and entry.pinned(now)
    }
    slot = preferred
    for offset in range(total_slots):
        candidate = (preferred + offset) % total_slots
        if candidate not in owned:
            slot = candidate
            break
    # Bounded memory: evict LRU unpinned assignments before growing.
    if existing is None and len(entries) >= _MAX_SLOT_CONVERSATIONS:
        evictable = sorted(
            (e.last_used, k) for k, e in entries.items() if not e.pinned(now)
        )
        for _used, key in evictable[: len(entries) - _MAX_SLOT_CONVERSATIONS + 1]:
            entries.pop(key, None)
    entry = _SlotEntry(slot=slot, last_used=_SLOT_CLOCK[0])
    if existing is None and len(entries) >= 4 * _MAX_SLOT_CONVERSATIONS:
        # Hard bound: every assignment is pinned, so this conversation
        # gets a transient (unremembered) slot instead of unbounded
        # registry growth. It still works; it just is not pinned.
        return entry
    entries[conversation_key] = entry
    return entry


def _entries_for(endpoint: str) -> Dict[str, _SlotEntry]:
    entries = _SLOT_ENDPOINTS.get(endpoint)
    if entries is None:
        if len(_SLOT_ENDPOINTS) >= _MAX_SLOT_ENDPOINTS:
            _SLOT_ENDPOINTS.pop(next(iter(_SLOT_ENDPOINTS)))
        entries = {}
        _SLOT_ENDPOINTS[endpoint] = entries
    return entries


def acquire_slot(
    base_url: Optional[str], conversation_key: str, total_slots: Optional[int],
) -> Optional[SlotLease]:
    """Pin a slot for one request; ``None`` when slot count is unknown."""
    if not conversation_key or not total_slots or total_slots < 1:
        return None
    endpoint = server_root(base_url)
    now = time.monotonic()
    with _SLOT_LOCK:
        entry = _assign_locked(
            _entries_for(endpoint), conversation_key, total_slots, now)
        entry.active += 1
        entry.hold_until = max(entry.hold_until, now + SLOT_HOLD_SECONDS)
        return SlotLease(endpoint, conversation_key, entry.slot)


def hold_slot(
    base_url: Optional[str], conversation_key: str,
    total_slots: Optional[int],
) -> Optional[int]:
    """Explicit pin (e.g. approval pending); pair with release_slot."""
    if not conversation_key or not total_slots or total_slots < 1:
        return None
    endpoint = server_root(base_url)
    now = time.monotonic()
    with _SLOT_LOCK:
        entry = _assign_locked(
            _entries_for(endpoint), conversation_key, total_slots, now)
        entry.holds += 1
        return entry.slot


def release_slot(base_url: Optional[str], conversation_key: str) -> None:
    endpoint = server_root(base_url)
    with _SLOT_LOCK:
        entry = _SLOT_ENDPOINTS.get(endpoint, {}).get(conversation_key)
        if entry is not None:
            entry.holds = max(0, entry.holds - 1)
            entry.hold_until = max(
                entry.hold_until, time.monotonic() + SLOT_HOLD_SECONDS)


def slot_assignments(base_url: Optional[str]) -> Dict[str, int]:
    """Snapshot for tests/benchmarks: conversation_key -> slot."""
    with _SLOT_LOCK:
        return {
            key: entry.slot
            for key, entry in _SLOT_ENDPOINTS.get(server_root(base_url), {}).items()
        }


# --- exact counting via /tokenize ---------------------------------------------
# One call per distinct whole-request text the ledger estimates (never
# per message), cached by content hash. The text is the request content;
# chat-template markers are not rendered, so the count omits template
# overhead -- still the server's own tokenizer over the real content,
# replacing the character-ratio heuristic. Any failure returns None and
# the calibrated heuristic takes over silently.

_TOKENIZE_LOCK = threading.Lock()
_TOKENIZE_CACHE: Dict[Tuple[str, str, str], int] = {}
_TOKENIZE_UNAVAILABLE: Dict[str, float] = {}


def tokenize_count(
    base_url: Optional[str], text: str, api_key: Optional[str] = None,
    timeout: float = _TOKENIZE_TIMEOUT_SECONDS, model: Optional[str] = None,
) -> Optional[int]:
    if not text:
        return 0
    if len(text) > _MAX_TOKENIZE_CHARS:
        return None
    root = server_root(base_url)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    key = (root, str(model or ""), digest)
    now = time.monotonic()
    with _TOKENIZE_LOCK:
        cached = _TOKENIZE_CACHE.get(key)
        if cached is not None:
            return cached
        if now < _TOKENIZE_UNAVAILABLE.get(root, 0.0):
            return None
    count: Optional[int] = None
    try:
        req = urllib.request.Request(
            f"{root}/tokenize",
            data=json.dumps(
                {"content": text, "add_special": False}).encode("utf-8"),
            headers={**_headers(api_key), "Content-Type": "application/json"},
        )
        with secure_urlopen(req, timeout=max(0.1, min(timeout, 5.0))) as resp:
            raw = resp.read(16_000_001)
        data = json.loads(raw.decode("utf-8")) if len(raw) <= 16_000_000 else None
        tokens = data.get("tokens") if isinstance(data, dict) else None
        if isinstance(tokens, list) and all(
                isinstance(t, int) and not isinstance(t, bool) for t in tokens):
            count = len(tokens)
        elif isinstance(data, dict):
            count = _positive_int(data.get("count"))
            if count is None and data.get("count") == 0:
                count = 0
    except Exception:
        count = None
    with _TOKENIZE_LOCK:
        if count is None:
            _TOKENIZE_UNAVAILABLE[root] = now + _NEGATIVE_TTL_SECONDS
        else:
            if len(_TOKENIZE_CACHE) >= _MAX_TOKENIZE_CACHE and key not in _TOKENIZE_CACHE:
                _TOKENIZE_CACHE.pop(next(iter(_TOKENIZE_CACHE)))
            _TOKENIZE_CACHE[key] = count
    return count


def exact_token_counter(
    base_url: Optional[str], api_key: Optional[str] = None,
    model: Optional[str] = None,
) -> Optional[Callable[[str], Optional[int]]]:
    """Neutral exact counter for the ledger, or None if not llama.cpp.

    Probing here is cached; the returned callable is the only thing that
    crosses into application code, and it already fails safe to None.
    """
    if probe_llamacpp(base_url, api_key) is None:
        return None
    root = server_root(base_url)
    return lambda text: tokenize_count(root, text, api_key, model=model)


# --- LM Studio native discovery -----------------------------------------------
# GET /api/v0/models -> {"data": [{"id", "type", "state",
# "max_context_length", "loaded_context_length", ...}]}. The loaded
# length is the runtime allocation and wins over the model maximum.
# Defensive: unknown shapes simply yield no enrichment.

def parse_lmstudio_models(data: Any) -> Dict[str, int]:
    """model id -> effective context length from /api/v0/models."""
    result: Dict[str, int] = {}
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return result
    for item in items[:256]:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        context = (
            _positive_int(item.get("loaded_context_length"))
            or _positive_int(item.get("max_context_length"))
            or _positive_int(item.get("context_length"))
        )
        if context is not None:
            result[model_id] = context
    return result


def fetch_lmstudio_contexts(
    base_url: Optional[str], api_key: Optional[str] = None,
    timeout: float = _PROBE_TIMEOUT_SECONDS,
) -> Dict[str, int]:
    root = server_root(base_url, default="http://localhost:1234")
    try:
        req = urllib.request.Request(
            f"{root}/api/v0/models", headers=_headers(api_key))
        with secure_urlopen(req, timeout=max(0.1, min(timeout, 5.0))) as resp:
            raw = resp.read(1_000_001)
        if len(raw) > 1_000_000:
            return {}
        return parse_lmstudio_models(json.loads(raw.decode("utf-8")))
    except Exception:
        return {}
