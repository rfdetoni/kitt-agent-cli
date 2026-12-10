"""Shared validation for remote worker control and artifact endpoints."""

import re
from urllib.parse import urlsplit

from kitt.security.network_policy import NetworkPolicy


def validate_runtime_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
        raise ValueError("invalid runtime ID")
    return value


def validate_remote_endpoint(value: str) -> tuple[str, bool]:
    endpoint = value.rstrip("/")
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError as exc:
        raise PermissionError("invalid remote runtime endpoint") from exc
    del port
    loopback = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))
        or any(ord(char) < 33 for char in endpoint)
        or "\\" in endpoint
    ):
        raise PermissionError(
            "remote runtime endpoint must use HTTPS or loopback HTTP without credentials"
        )
    ok, reason = NetworkPolicy.validate_url(
        endpoint, allow_private=True, allow_loopback=True, resolve_dns=False
    )
    if not ok:
        raise PermissionError(f"remote runtime endpoint blocked: {reason}")
    return endpoint, loopback
