"""Shared HTTP error and retry parsing for provider adapters."""
from __future__ import annotations


import urllib.error
import json
import math
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Optional

from kitt.domain.providers import (
    ProviderAuthError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderProtocolError,
    ProviderContextOverflowError,
    ProviderModelNotFoundError,
)
from kitt.adapters.providers.http_security import read_error_body


def _retry_after_seconds(headers) -> Optional[float]:
    if not headers:
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        pass
    try:
        when = parsedate_to_datetime(str(raw))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def _body_retry_after_seconds(body: str) -> Optional[float]:
    """Parse FreeLLMAPI reset hints without assuming a Retry-After header."""
    try:
        payload = json.loads(body)
    except (TypeError, ValueError):
        payload = None
    details = payload.get("error", payload) if isinstance(payload, dict) else None
    if isinstance(details, dict):
        reset_ms = details.get("retryAtMs")
        if isinstance(reset_ms, (int, float)) and not isinstance(reset_ms, bool):
            seconds = (reset_ms / 1000.0) - time.time()
            if math.isfinite(seconds) and seconds >= 0:
                return seconds
        for name in ("retryAfter", "retry_after", "retry_after_seconds"):
            value = details.get(name)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if math.isfinite(value) and value >= 0:
                    return float(value)
    # FreeLLMAPI also reports human-readable reset ETAs on routing exhaustion.
    message = str(details.get("message") or "") if isinstance(details, dict) else ""
    match = re.search(r"soonest reset\s*~\s*(\d+)\s*([smh])\b", message, re.I)
    if match:
        return float(match.group(1)) * {"s": 1, "m": 60, "h": 3600}[match.group(2).lower()]
    return None


_CONTEXT_OVERFLOW_MARKERS = (
    "context_length_exceeded",
    "maximum context length",
    "max context length",
    "context window exceeded",
    "exceeds the available context",
    "exceeds maximum context",
    "exceeds the context",
    "input length exceeds",
    "prompt is too long",
    "too many tokens",
    "token count exceeds",
    "exceeds the maximum number of tokens",
    "maximum number of tokens",
    "reduce the length of the messages",
    "context limit",
    "input is too long",
    "request too large",
    "n_ctx",
)
_CONTEXT_LIMIT_RE = re.compile(
    r"(?:"
    r"maximum context length is\s+(\d+)"
    r"|context (?:size|window|limit)[^0-9]{0,20}(\d+)"
    r"|n_ctx\s*[=:]\s*(\d+)"
    r"|limit (?:is|of)\s+(\d+)\s*tokens"
    r")",
    re.IGNORECASE,
)


def is_context_overflow_message(text: object) -> bool:
    """True when a provider message reports context-window exhaustion."""
    lowered = str(text or "").casefold()
    return bool(lowered) and any(marker in lowered for marker in _CONTEXT_OVERFLOW_MARKERS)


def extract_context_limit_tokens(text: object) -> Optional[int]:
    """Parse server-reported context token limit when present and plausible."""
    match = _CONTEXT_LIMIT_RE.search(str(text or ""))
    if not match:
        return None
    for group in match.groups():
        if group:
            value = int(group)
            if 256 <= value <= 10_000_000:
                return value
    return None


def handle_http_error(e: urllib.error.HTTPError, url: str, body: Optional[str] = None) -> None:
    """Translate bounded, redacted HTTP failures into typed provider errors."""
    if body is None:
        body = read_error_body(e)
    msg = f"HTTP {e.code}: {e.reason}" + (f" - {body}" if body else "")

    if e.code == 413 or (e.code in (400, 422) and is_context_overflow_message(body)):
        raise ProviderContextOverflowError(f"Provider context overflow ({msg})")
    if e.code in (401, 403):
        raise ProviderAuthError(f"Authentication failed for provider endpoint ({msg})")
    if e.code == 404:
        try:
            payload = json.loads(body)
        except (TypeError, ValueError, RecursionError):
            payload = None
        details = payload.get("error") if isinstance(payload, dict) else None
        code = details.get("code") if isinstance(details, dict) else details
        if code == "model_not_found":
            guidance = "" if "/v1/models" in body else "; refresh the provider model list (GET /v1/models for OpenAI-compatible endpoints) and select the exact model id"
            raise ProviderModelNotFoundError(f"Requested model not found ({msg}){guidance}")
        raise ProviderModelNotFoundError(f"Model or endpoint not found ({msg})")
    if e.code == 429:
        header_delay = _retry_after_seconds(e.headers)
        body_delay = _body_retry_after_seconds(body)
        retry_after = max(
            (value for value in (header_delay, body_delay) if value is not None),
            default=None,
        )
        raise ProviderRateLimitError(
            f"Rate limited by provider ({msg})",
            retry_after=retry_after,
        )
    if e.code in (408, 504):
        raise ProviderTimeoutError(f"Provider request timed out ({msg})")
    if e.code >= 500:
        raise ProviderConnectionError(f"Provider server error ({msg})")
    raise ProviderProtocolError(f"Provider protocol error ({msg})")
