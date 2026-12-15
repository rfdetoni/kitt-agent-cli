"""Classify processing locality, independently of gateway bind address."""
from __future__ import annotations
import ipaddress
from urllib.parse import urlparse

LOCAL_BACKENDS = frozenset({"ollama", "lmstudio", "llamacpp", "llama.cpp", "rustingstrata", "strata", "local", "localai", "vllm"})

def profile_processing_is_local(profile) -> bool:
    backend = str(getattr(profile, "backend", "") or "").strip().lower()
    protocol = str(getattr(profile, "protocol", "") or "").strip().lower()
    if "kitt" in protocol and "proxy" in protocol:
        return False
    if backend not in LOCAL_BACKENDS:
        return False
    endpoint = str(getattr(profile, "base_url", "") or "").strip()
    if not endpoint:
        # Only Ollama's protocol has a known implicit loopback endpoint.
        # OpenAI-compatible adapters otherwise default to a cloud URL.
        return (backend == "ollama" and protocol in {"", "ollama-chat", "ollama-generate"}) or (
            backend in {"llamacpp", "llama.cpp"} and protocol in {"", "llamacpp"}) or (
            backend in {"rustingstrata", "strata"} and protocol in {"", "rustingstrata"})
    try:
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return False
        if parsed.hostname.lower() == "localhost":
            return True
        return ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        return False
