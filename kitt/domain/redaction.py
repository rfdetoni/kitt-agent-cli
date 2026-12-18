from __future__ import annotations

import re
from typing import Any

from kitt.domain.sensitive_data import SensitiveDataScanner


SECRET_PATTERNS = [
    re.compile(r"(?i)(authorization:\s*bearer\s+)[^\s]+"),
    re.compile(r"(?i)\b(api[_-]?key|secret|token|password)\b\s*[:=]\s*[^\s,;]+"),
    re.compile(r"\b(?:sk|ghp|github_pat)[_-][A-Za-z0-9_\-]{12,}\b"),
]


def redact(text: str) -> str:
    value = SensitiveDataScanner.scan_and_redact(str(text or "")).clean_text
    for pattern in SECRET_PATTERNS:
        if pattern.groups:
            value = pattern.sub(
                lambda match: (
                    (match.group(1) if match.lastindex else "") + "[REDACTED]"
                ),
                value,
            )
        else:
            value = pattern.sub("[REDACTED]", value)
    return value


_SENSITIVE_KEY = re.compile(
    r"(authorization|cookie|token|secret|password|passwd|api[-_]?key|credential|csrf|xsrf)",
    re.IGNORECASE,
)


_TOKEN_COUNT_KEYS = frozenset({
    "prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens",
    "cached_tokens", "prefix_tokens", "new_prefill_tokens", "cache_read_input_tokens",
})


def redact_value(value: Any, key: str = "") -> Any:
    # Counter names contain "token" but only bounded integers are telemetry.
    if key in _TOKEN_COUNT_KEYS and (value is None or (type(value) is int and 0 <= value <= 1_000_000_000)):
        return value
    if key and _SENSITIVE_KEY.search(key):
        return "[REDACTED]"
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {
            str(child_key): redact_value(child_value, str(child_key))
            for child_key, child_value in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return [redact_value(item) for item in value]
    return value
