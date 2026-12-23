"""Local-model tiers, budgets, sampling and derived capabilities.

Pure domain logic: every number here is a documented function of the real
context window / discovered capabilities, not a per-model magic constant.
Cloud profiles keep their configured behaviour; the helpers only *scale
defaults* and never override an explicit user configuration.
"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, replace
from typing import Any, Dict, Optional

LOCAL_BACKENDS = frozenset({"ollama", "lmstudio", "llamacpp", "llama.cpp", "rustingstrata", "strata", "local", "localai", "vllm", "neuralsplice"})
# Backends whose adapter can emit native function calls today.
NATIVE_TOOL_BACKENDS = frozenset({
    "ollama", "lmstudio", "llamacpp", "llama.cpp", "rustingstrata", "strata", "local", "localai", "vllm",
    "openai", "openrouter", "deepseek", "groq", "together", "mistral", "anthropic", "gemini",
})
DEFAULT_MAX_OUTPUT_TOKENS = 1200  # historical ModelProfile default
DEFAULT_LOCAL_KEEP_ALIVE = "10m"


_LAN_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "fe80::/10",
))
# Link-local ranges reserved for common cloud metadata and task credentials.
_METADATA_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in (
    "169.254.169.0/24", "169.254.170.0/24",
))
_LAN_PROTOCOLS = {
    "ollama": {"", "ollama-chat", "ollama-generate"},
    "llamacpp": {"", "llamacpp", "openai-chat-completions", "openai-compatible"},
    "llama.cpp": {"", "llamacpp", "openai-chat-completions", "openai-compatible"},
    "rustingstrata": {"", "rustingstrata"},
    "strata": {"", "rustingstrata"},
    "neuralsplice": {"", "neuralsplice"},
    **{key: {"", "openai-chat-completions", "openai-compatible"}
       for key in ("local", "localai", "lmstudio", "vllm")},
}


def is_lan_ip(host: str) -> bool:
    """Only literal private/link-local addresses, not DNS, special or metadata."""
    if "%" in host:
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (any(address in network for network in _LAN_NETWORKS)
            and not any(address in network for network in _METADATA_NETWORKS))


def is_trusted_lan_profile(profile: Any) -> bool:
    """Eligible opt-in, not endpoint authorization (the transport also checks trust)."""
    if getattr(profile, "trust_local_network", False) is not True:
        return False
    backend = str(getattr(profile, "backend", "") or "").strip().lower()
    protocol = str(getattr(profile, "protocol", "") or "").strip().lower()
    if protocol not in _LAN_PROTOCOLS.get(backend, ()):
        return False
    endpoint = str(getattr(profile, "base_url", "") or "").strip()
    match = re.fullmatch(
        r"https?://([^/:?#@\[\]\s]+|\[[^\]\s]+\])(?::([0-9]{1,5}))?(?:/[^?#\s]*)?",
        endpoint, re.IGNORECASE,
    )
    return bool(match and "\\" not in endpoint
                and (match[2] is None or 0 < int(match[2]) < 65536)
                and is_lan_ip(match[1].strip("[]")))


def is_local_profile(profile: Any) -> bool:
    """True for loopback or an explicitly opted-in private LAN profile."""
    if is_trusted_lan_profile(profile):
        return True
    backend = str(getattr(profile, "backend", "") or "").strip().lower()
    protocol = str(getattr(profile, "protocol", "") or "").strip().lower()
    if "proxy" in protocol or "proxy" in backend:
        return False
    if backend == "kitt-inference":
        # A native loopback inference server is a local model. Its separately
        # authorized LAN transport is not a loopback privacy grant.
        if protocol not in {"", "kitt-inference"}:
            return False
        endpoint = str(getattr(profile, "base_url", "") or "").strip()
        match = re.fullmatch(r"https?://(127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?(?:/v1)?/?", endpoint, re.IGNORECASE)
        return bool(match and (match[2] is None or 0 < int(match[2]) <= 65535))
    if backend not in LOCAL_BACKENDS:
        return False
    endpoint = str(getattr(profile, "base_url", "") or "").strip()
    if not endpoint:
        return (backend == "ollama" and protocol in {"", "ollama-chat", "ollama-generate"}) or (
            backend in {"llamacpp", "llama.cpp"} and protocol in {"", "llamacpp"}) or (
            backend in {"rustingstrata", "strata"} and protocol in {"", "rustingstrata"})
    # Manual host extraction: domain layer may not import urllib.
    match = re.match(
        r"^https?://([^/:?#@\[\]]+|\[[^\]]+\])(?::[0-9]+)?(?:[/?#]|$)",
        endpoint,
        re.IGNORECASE,
    )
    if not match:
        return False
    host = match.group(1).strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class WindowTier:
    """Per-window prompt budgets. Fractions of the window, capped at the
    historical large-window defaults so big models see no regression."""

    name: str
    guidelines_chars: int
    memory_tokens: int
    harness_chars: int
    skill_description_chars: int
    repo_map_tokens: int
    history_tokens: int
    default_max_output_tokens: int


def tier_for_window(context_window: int) -> WindowTier:
    window = max(1024, int(context_window or 0))
    if window <= 4096:
        return WindowTier("tiny", 2000, 80, 500, 80, 600, 500, 768)
    if window <= 8192:
        return WindowTier("small", 4000, 150, 1000, 120, 1200, 1000, 1024)
    if window <= 16384:
        return WindowTier("medium", 8000, 220, 1500, 160, 2500, 2000, 1536)
    if window <= 32768:
        return WindowTier("large", 16000, 300, 2000, 200, 5000, 4000, 2048)
    return WindowTier("xlarge", 16000, 300, 2000, 200, 8192, 8000, 3072)


_TIER_WINDOWS = {"tiny": 4096, "small": 8192, "medium": 16384}


def tier_for_profile(profile: Any) -> WindowTier:
    override = getattr(profile, "tier", None)
    if isinstance(override, str) and override in _TIER_WINDOWS:
        return tier_for_window(_TIER_WINDOWS[override])
    window = effective_context_window(profile) or 32768
    if str(getattr(profile, "backend", "") or "").lower() == "kitt-inference":
        # A long advertised window is not evidence of a large model. Use a
        # conservative default only for an unambiguous dense size in its ID;
        # aliases without a size and mixture-of-experts keep the window tier.
        model = str(getattr(profile, "model", "") or "").lower()
        sizes = re.findall(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)b(?![a-z0-9])", model)
        if len(sizes) == 1 and not re.search(r"(?:^|[-_.])(?:moe|a\d+(?:\.\d+)?b)(?:$|[-_.])", model):
            size = float(sizes[0])
            if 0 < size <= 8:
                automatic = 4096 if size <= 2 else 8192 if size <= 4 else 16384
                window = min(window, automatic)
    return tier_for_window(window)


def uses_local_model_budget(profile: Any) -> bool:
    """True for local loopback models and KITT Inference LAN/local servers.

    LAN servers traverse the network so they must NOT receive loopback
    privacy/egress privileges, yet they run local weights and share
    local-model prompt/sampling budgets.
    """
    backend = str(getattr(profile, "backend", "") or "").strip().lower()
    protocol = str(getattr(profile, "protocol", "") or "").strip().lower()
    return backend == "kitt-inference" or protocol == "kitt-inference" or is_local_profile(profile)


def is_small_local(profile: Any) -> bool:
    """Local or KITT Inference model where auxiliary LLM calls and abstract prompts hurt."""
    return uses_local_model_budget(profile) and tier_for_profile(profile).name in {"tiny", "small", "medium"}


def effective_context_window(profile: Any) -> int:
    """Configured window, never above the discovered model window."""
    configured = int(getattr(profile, "context_window", 0) or 0)
    discovered = getattr(profile, "discovered_context_window", None)
    if isinstance(discovered, int) and discovered > 0:
        return min(configured, discovered) if configured > 0 else discovered
    return configured


def apply_allocated_context(profile: Any, actual: int):
    """Use an exact live server receipt; preserve a discernible operator cap.

    The legacy 4096 preset and default 32768 window were normally generated;
    so was a value matching prior discovery. Other legacy numeric values
    remain capped, and an explicit auto_context=False always wins.
    """
    from kitt.domain.entities import DEFAULT_CONTEXT_WINDOW

    if type(actual) is not int or actual <= 0:
        raise ValueError("Allocated context must be a positive integer")
    configured = profile.context_window
    automatic = getattr(profile, "auto_context", None)
    if type(automatic) is not bool:
        automatic = (configured in (None, 0, 4096, DEFAULT_CONTEXT_WINDOW)
                     or configured == getattr(profile, "discovered_context_window", None))
    return replace(profile, context_window=actual if automatic else configured,
                   discovered_context_window=actual, auto_context=automatic)


def effective_max_output_tokens(profile: Any, intent: str = "") -> int:
    """Scale the historical 1200-token default; respect explicit config.

    A configured value different from the historical default is treated as
    explicit, capped to at most 25% of the context window (floor 256) so large
    output configs cannot starve input/tool-output budgets. Implementation-like
    intents get the tier budget; questions get half of it (floor 512).
    """
    window = effective_context_window(profile)
    configured = int(getattr(profile, "max_output_tokens", 0) or 0)
    if configured and configured != DEFAULT_MAX_OUTPUT_TOKENS:
        if window > 0:
            return min(configured, max(256, window // 4))
        return configured
    tier = tier_for_profile(profile)
    base = tier.default_max_output_tokens
    if str(intent or "").upper() in {"ASK", "DOCUMENT"}:
        return max(512, base // 2)
    return base


def tool_output_token_cap(context_window: int) -> int:
    """One tool result may use at most ~1/8 of the window (256..8000)."""
    window = max(1024, int(context_window or 0))
    return max(256, min(8000, window // 8))


def has_dedicated_context_profile(context_profile: Any, execution_profile: Any) -> bool:
    """Return whether ``context_profile`` targets a distinct model/endpoint."""
    if context_profile is None or execution_profile is None:
        return False

    def _identity(profile: Any) -> tuple[str, str, str]:
        return (
            str(getattr(profile, "backend", "") or "").strip().lower(),
            str(getattr(profile, "model", "") or "").strip(),
            str(getattr(profile, "base_url", "") or "").strip().rstrip("/"),
        )

    return _identity(context_profile) != _identity(execution_profile)


def auxiliaries_allowed(
    profile: Any, config: Any = None, *, context_profile: Any = None,
) -> bool:
    """Whether auxiliary LLM calls (classifier/architect/summary/compaction)
    may run. ``local_aux_llm``: auto (default) disables them for small local
    models unless a dedicated context profile is configured, on forces them,
    off disables everywhere."""
    mode = str(getattr(config, "local_aux_llm", "auto") or "auto").strip().lower()
    if mode == "off":
        return False
    if mode == "on":
        return True
    if context_profile is not None and has_dedicated_context_profile(context_profile, profile):
        return True
    return not is_small_local(profile)


# Sampling defaults per local model family. Temperature stays at the
# profile value (0.0 by default, right for code); these only tame the
# repetition loops small local models fall into. Explicit profile fields
# (top_p / repeat_penalty / seed) always win.
_FAMILY_SAMPLING = (
    ("qwen", {"top_p": 0.9, "repeat_penalty": 1.05}),
    ("devstral", {"top_p": 0.95, "repeat_penalty": 1.0}),
    ("mistral", {"top_p": 0.95, "repeat_penalty": 1.0}),
    ("llama", {"top_p": 0.9, "repeat_penalty": 1.1}),
    ("gemma", {"top_p": 0.95, "repeat_penalty": 1.05}),
    ("lfm", {"top_p": 0.9, "repeat_penalty": 1.05}),
    ("deepseek", {"top_p": 0.95, "repeat_penalty": 1.0}),
)
TEXT_ENVELOPE_STOP = ("</kitt-tool>",)


def sampling_for_profile(profile: Any, *, native_tools: bool = False) -> Dict[str, Any]:
    """Sampling options for a local/inference profile; empty dict for cloud."""
    if not uses_local_model_budget(profile):
        return {}
    model = str(getattr(profile, "model", "") or "").lower()
    sampling: Dict[str, Any] = {"top_p": 0.9, "repeat_penalty": 1.05}
    for family, values in _FAMILY_SAMPLING:
        if family in model:
            sampling.update(values)
            break
    for field_name in ("top_p", "repeat_penalty", "seed"):
        explicit = getattr(profile, field_name, None)
        if explicit is not None:
            sampling[field_name] = explicit
    if not native_tools:
        # Stop right after a complete text tool envelope instead of letting
        # a small model ramble into a second invented call.
        sampling["stop"] = list(TEXT_ENVELOPE_STOP)
    return sampling


def native_tools_supported(profile: Any) -> bool:
    """Native function calling, derived from adapter + discovered support.

    Local model servers are model-dependent: Ollama/LM Studio/vLLM only
    count when discovery/config says the model supports tools. Known
    cloud OpenAI-compatible adapters always send tools, so they count at
    the adapter level. The reverse proxy has its own envelope contract.
    """
    backend = str(getattr(profile, "backend", "") or "").strip().lower()
    protocol = str(getattr(profile, "protocol", "") or "").strip().lower()
    if "proxy" in backend or "proxy" in protocol:
        return False
    if backend == "kitt-inference" or protocol == "kitt-inference":
        return bool(getattr(profile, "supports_tools", False))
    if backend in LOCAL_BACKENDS or protocol == "ollama-chat":
        return bool(getattr(profile, "supports_tools", False))
    if backend in NATIVE_TOOL_BACKENDS or protocol in {
        "openai-chat-completions", "openai-responses", "openai-compatible",
        "anthropic-messages", "gemini-native",
    }:
        return True
    return bool(getattr(profile, "supports_tools", False))


_THINK_RE = re.compile(r"<think>.*?(?:</think>|$)\s*", re.DOTALL)


def strip_thinking(text: Any) -> str:
    """Remove <think> blocks so reasoning never re-enters history/context."""
    return _THINK_RE.sub("", str(text or "")).strip()


def capabilities_for_profile(profile: Any, *, profile_name: str = ""):
    """Routing capabilities derived from window + discovered support.

    Scores are a documented function of signals we actually have: window
    size (log-ish steps), native tool support and locality. They are
    routing hints, not quality claims; the local eval harness can replace
    them with measured values per model.
    """
    from kitt.domain.routing import ModelCapabilities

    window = max(1024, effective_context_window(profile) or 32768)
    local = is_local_profile(profile)
    native = native_tools_supported(profile)
    # 4k -> .55, 8k -> .65, 16k -> .75, 32k -> .85, 64k+ -> .9
    window_score = min(0.9, 0.45 + 0.1 * max(0, (window.bit_length() - 12)))
    backend = str(getattr(profile, "backend", "") or "").lower()
    return ModelCapabilities(
        profile_name=profile_name or str(getattr(profile, "model", "") or backend or "model"),
        tier="small" if tier_for_profile(profile).name in {"tiny", "small", "medium"} else "large",
        input_context_limit=window,
        max_output_tokens=effective_max_output_tokens(profile),
        supports_json=bool(getattr(profile, "supports_json", False)) or backend in {"ollama", "rustingstrata", "strata"},
        supports_native_tools=native,
        tool_call_reliability=0.85 if native else (0.6 if getattr(profile, "supports_tools", False) else 0.45),
        code_edit_score=round(window_score, 2),
        reasoning_score=round(max(0.4, window_score - (0.05 if local else 0.0)), 2),
        languages=(),
        is_local=local,
        privacy_class="local" if local else "cloud",
    )


# --- F4: on-demand context window + think-off action rounds -----------------
#
# Ollama allocates the KV cache for the ``num_ctx`` it is sent: asking for
# the full discovered window on a small turn wastes VRAM that could keep
# more layers on GPU (or a second model resident). The turn already
# estimates its input (calibrated ledger / exact tokenize); the request
# window only needs that projection plus the output reserve, rounded up
# in coarse steps so consecutive rounds usually reuse the same allocation
# (changing num_ctx can make Ollama reload the model / drop KV reuse, so
# the client additionally stabilizes the value grow-only within a turn).

NUM_CTX_STEP = 2048
NUM_CTX_FLOOR = 2048


def on_demand_context_window(
    window: int,
    projected_input_tokens: Optional[int],
    output_reserve_tokens: int,
) -> int:
    """Smallest stepped window covering projection + output reserve.

    Never above the effective (configured/discovered) window, never
    below the projection + reserve unless the window itself is smaller,
    and never below a sane floor. Without a projection (callers that do
    not estimate, e.g. auxiliary calls) the full window is kept: no
    second, divergent estimate is invented here.
    """
    window = int(window or 0)
    if window <= 0:
        return window
    if not isinstance(projected_input_tokens, int) or isinstance(
        projected_input_tokens, bool
    ) or projected_input_tokens <= 0:
        return window
    need = projected_input_tokens + max(0, int(output_reserve_tokens or 0))
    stepped = -(-need // NUM_CTX_STEP) * NUM_CTX_STEP
    return min(window, max(min(NUM_CTX_FLOOR, window), stepped))


def default_think(profile: Any, *, action_round: bool) -> Optional[bool]:
    """Default ``think`` when neither caller nor profile config set it.

    Hybrid reasoning models (discovered ``thinking`` capability, e.g.
    qwen3) burn the small window on reasoning before emitting an action;
    in tiny/small tiers action rounds therefore default to think=False.
    The final synthesis (a no-tool call) and larger tiers keep the
    server default, and an explicit caller/profile value always wins
    over this default. Simple no-tool calls on small local models keep
    the historical think=False.
    """
    if not uses_local_model_budget(profile):
        return None
    if action_round:
        override = getattr(profile, "action_rounds_think_off", None)
        if override is True or (
            override is None and getattr(profile, "supports_thinking", False)
            and tier_for_profile(profile).name in {"tiny", "small"}
        ):
            return False
        return None
    if getattr(profile, "action_rounds_think_off", None) is not None:
        return None  # an action-only setting leaves non-action rounds to the server
    if is_small_local(profile):
        return False
    return None


def reasoning_budget_for_effort(effort: Optional[int]) -> tuple[str, int]:
    """Map 0..100 user reasoning_effort to (label, thinking_budget_tokens).

    None defaults to medium (50 -> 512 tokens). Separate from max_output_tokens.
    """
    if effort is None:
        return ("medium", 512)
    val = max(0, min(100, int(effort)))
    if val == 0:
        return ("none", 0)
    if val <= 25:
        return ("low", 128)
    if val <= 60:
        return ("medium", 512)
    if val <= 85:
        return ("high", 1024)
    return ("max", 2048)


# --- F6: economic session warm (preload) ------------------------------------
#
# Preloading a local model / prefilling the frozen prefix during idle
# time moves that cost off the first turn's critical path, but the call
# itself is not free: it burns compute that is wasted if the session
# never sends a turn, and pointless if the model is already resident.
# Token-equivalent accounting (prefill tokens are the unit; a model
# load is folded into the prefix size by the caller when it dominates):
#
#   expected_miss_cost = miss_probability * prefix_tokens
#   warm_cost          = fixed_call_cost
#                        + (1 - use_probability) * prefix_tokens
#   warm  <=>  expected_miss_cost > warm_cost
#
# ``miss_probability`` is the chance the first turn would pay the full
# load/prefill itself (cold session ~0.8; known-resident ~0.05).
# ``use_probability`` is the chance the session actually sends a turn
# while the preload is still resident. The fixed cost covers the extra
# HTTP round trip + one decode token, in the same token-equivalents.

WARM_FIXED_CALL_COST_TOKENS = 32
WARM_KEEP_ALIVE = "30m"  # extended residency for a preload (vs 10m turns)
WARM_TIMEOUT_SECONDS = 2.0  # a warm must never stall the first turn


@dataclass(frozen=True)
class WarmDecision:
    should_warm: bool
    expected_miss_cost: float
    warm_cost: float
    reason: str


def warm_decision(
    *,
    prefix_tokens: int,
    miss_probability: float = 0.8,
    use_probability: float = 0.9,
    fixed_call_cost_tokens: int = WARM_FIXED_CALL_COST_TOKENS,
) -> WarmDecision:
    """Decide whether a session preload pays for itself (see above)."""
    prefix = max(0, int(prefix_tokens or 0))
    miss_p = min(1.0, max(0.0, float(miss_probability)))
    use_p = min(1.0, max(0.0, float(use_probability)))
    expected_miss = miss_p * prefix
    warm_cost = max(0, int(fixed_call_cost_tokens)) + (1.0 - use_p) * prefix
    if prefix <= 0:
        return WarmDecision(False, expected_miss, warm_cost,
                            "no prefix to preload")
    if expected_miss > warm_cost:
        return WarmDecision(
            True, expected_miss, warm_cost,
            f"expected miss {expected_miss:.0f} > warm cost {warm_cost:.0f}")
    return WarmDecision(
        False, expected_miss, warm_cost,
        f"expected miss {expected_miss:.0f} <= warm cost {warm_cost:.0f}")
