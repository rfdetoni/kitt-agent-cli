"""Persisted token-calibration factors, per model + quantization.

The in-session ledger learns a factor from real provider usage
(``TokenLedger.observe_request``); without persistence every new
session/conversation starts at factor 1.0 and re-learns it. This store
keeps a bounded rolling median of observed factors in the existing
private-state JSON mechanism (``kitt.security.private_state`` — no new
database), so a new session starts calibrated.

Trust rules: a sample outside the sane factor range is discarded, and
the median is only trusted after ``MIN_SAMPLES`` observations, so one
outlier (or one garbled usage report) cannot poison later sessions.
Only factor samples, their count and a timestamp are stored — never
prompt content, and the key is a digest, not the endpoint/model text.
Every failure degrades to "no calibration" instead of breaking a turn.
"""
from __future__ import annotations

import hashlib
import json
import math
import statistics
import time
from pathlib import Path
from typing import Any, Optional

MIN_SAMPLES = 3
MAX_SAMPLES = 16
MAX_ENTRIES = 64
FACTOR_MIN = 0.5
FACTOR_MAX = 2.0
_MAX_BYTES = 256 * 1024


def calibration_key(
    backend: Any, base_url: Any, model: Any, quantization: Any = None
) -> str:
    """Digest key for one model build; quantization joins when known."""
    identity = [
        str(backend or "").strip().lower(),
        str(base_url or "").strip().rstrip("/").lower(),
        str(model or "").strip(),
        str(quantization or "").strip().upper(),
    ]
    return hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()[:32]


def _sane_factor(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    factor = float(value)
    if not math.isfinite(factor) or not FACTOR_MIN <= factor <= FACTOR_MAX:
        return None
    return factor


def _samples(entry: Any) -> list[float]:
    if not isinstance(entry, dict):
        return []
    raw = entry.get("samples")
    if not isinstance(raw, list):
        return []
    return [
        factor
        for factor in (_sane_factor(item) for item in raw[-MAX_SAMPLES:])
        if factor is not None
    ]


def trusted_factor_from_samples(samples: list[float]) -> Optional[float]:
    if len(samples) < MIN_SAMPLES:
        return None
    return _sane_factor(statistics.median(samples))


class CalibrationStore:
    """Rolling-median calibration factors in one private JSON file."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        persistence_enabled: bool = True,
    ):
        self._path = Path(path) if path is not None else None
        self.persistence_enabled = persistence_enabled

    def _resolve_path(self) -> Optional[Path]:
        if not self.persistence_enabled:
            return None
        if self._path is not None:
            return self._path
        try:
            from kitt.security.private_state import ensure_private_dir, kitt_home

            self._path = (
                ensure_private_dir(kitt_home() / "calibration")
                / "token-calibration.json"
            )
        except Exception:
            return None  # private state unavailable: degrade, never fail
        return self._path

    def trusted_factor(self, key: str) -> Optional[float]:
        path = self._resolve_path()
        if path is None:
            return None
        try:
            from kitt.security.private_state import secure_read_json

            data = secure_read_json(path, default={}, max_bytes=_MAX_BYTES)
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        return trusted_factor_from_samples(_samples(data.get(key)))

    def record(self, key: str, factor: Any) -> Optional[float]:
        """Add one observed factor; return the trusted median, if any."""
        sample = _sane_factor(factor)
        if sample is None:
            return None
        path = self._resolve_path()
        if path is None:
            return None
        try:
            from kitt.security.private_state import locked_json_update

            with locked_json_update(
                path, default={}, max_bytes=_MAX_BYTES
            ) as data:
                if not isinstance(data, dict):
                    data.clear()
                samples = (_samples(data.get(key)) + [sample])[-MAX_SAMPLES:]
                data[key] = {
                    "samples": samples,
                    "count": len(samples),
                    "updated_at": int(time.time()),
                }
                # Bounded: evict least-recently-updated model entries.
                while len(data) > MAX_ENTRIES:
                    oldest = min(
                        data,
                        key=lambda k: (
                            data[k].get("updated_at", 0)
                            if isinstance(data[k], dict)
                            else 0
                        ),
                    )
                    if oldest == key:
                        break
                    data.pop(oldest, None)
                return trusted_factor_from_samples(samples)
        except Exception:
            return None
