"""Local-model tiers, budgets, sampling and derived capabilities.

Pure domain logic: every number here is a documented function of the real
context window / discovered capabilities, not a per-model magic constant.
Cloud profiles keep their configured behaviour; the helpers only *scale
defaults* and never override an explicit user configuration.
"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from typing import Any, Dict, Optional

LOCAL_BACKENDS = frozenset({"ollama", "lmstudio", "local", "localai", "vllm"})
# Backends whose adapter can emit native function calls today.
NATIVE_TOOL_BACKENDS = frozenset({
    "ollama", "lmstudio", "local", "localai", "vllm",
    "openai", "openrouter", "deepseek", "groq", "together", "mistral",
})
DEFAULT_MAX_OUTPUT_TOKENS = 1200  # historical ModelProfile default
DEFAULT_LOCAL_KEEP_ALIVE = "10m"


def is_local_profile(profile: Any) -> bool:
    """True when processing stays on this machine (loopback endpoint)."""
    backend = str(getattr(profile, "backend", "") or "").strip().lower()
    protocol = str(getattr(profile, "protocol", "") or "").strip().lower()
    if "proxy" in protocol or "proxy" in backend:
        return False
    if backend not in LOCAL_BACKENDS:
        return False
    endpoint = str(getattr(profile, "base_url", "") or "").strip()
    if not endpoint:
        return backend == "ollama" and protocol in {"", "ollama-chat", "ollama-generate"}
    # Manual host extraction: domain layer may not import urllib.
    match = re.match(r"^(https?)://([^/:?#\[\]]+|\[[^\]]+\])", endpoint)
    if not match:
        return False
    host = match.group(2).strip("[]").lower()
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


def is_small_local(profile: Any) -> bool:
    """Local model where auxiliary LLM calls and abstract prompts hurt."""
    return is_local_profile(profile) and int(getattr(profile, "context_window", 0) or 0) <= 16384


def effective_context_window(profile: Any) -> int:
    """Configured window, never above the discovered model window."""
    configured = int(getattr(profile, "context_window", 0) or 0)
    discovered = getattr(profile, "discovered_context_window", None)
    if isinstance(discovered, int) and discovered > 0:
        return min(configured, discovered) if configured > 0 else discovered
    return configured


def effective_max_output_tokens(profile: Any, intent: str = "") -> int:
    """Scale the historical 1200-token default; respect explicit config.

    A configured value different from the historical default is treated as
    explicit and returned unchanged. Implementation-like intents get the
    tier budget; questions get half of it (floor 512).
    """
    configured = int(getattr(profile, "max_output_tokens", 0) or 0)
    if configured and configured != DEFAULT_MAX_OUTPUT_TOKENS:
        return configured
    tier = tier_for_window(effective_context_window(profile) or 32768)
    base = tier.default_max_output_tokens
    if str(intent or "").upper() in {"ASK", "DOCUMENT"}:
        return max(512, base // 2)
    return base


def tool_output_token_cap(context_window: int) -> int:
    """One tool result may use at most ~1/8 of the window (256..8000)."""
    window = max(1024, int(context_window or 0))
    return max(256, min(8000, window // 8))


def auxiliaries_allowed(profile: Any, config: Any = None) -> bool:
    """Whether auxiliary LLM calls (classifier/architect/summary/compaction)
    may run. ``local_aux_llm``: auto (default) disables them for small local
    models, on forces them, off disables everywhere."""
    mode = str(getattr(config, "local_aux_llm", "auto") or "auto").strip().lower()
    if mode == "off":
        return False
    if mode == "on":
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
    """Sampling options for a local profile; empty dict for cloud."""
    if not is_local_profile(profile):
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
    if backend in LOCAL_BACKENDS or protocol == "ollama-chat":
        return bool(getattr(profile, "supports_tools", False))
    if backend in NATIVE_TOOL_BACKENDS or protocol in {
        "openai-chat-completions", "openai-responses", "openai-compatible",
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
        tier="small" if window <= 16384 else "large",
        input_context_limit=window,
        max_output_tokens=effective_max_output_tokens(profile),
        supports_json=bool(getattr(profile, "supports_json", False)) or backend == "ollama",
        supports_native_tools=native,
        tool_call_reliability=0.85 if native else (0.6 if getattr(profile, "supports_tools", False) else 0.45),
        code_edit_score=round(window_score, 2),
        reasoning_score=round(max(0.4, window_score - (0.05 if local else 0.0)), 2),
        languages=(),
        is_local=local,
        privacy_class="local" if local else "cloud",
    )
