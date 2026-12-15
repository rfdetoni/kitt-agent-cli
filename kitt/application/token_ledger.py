"""Incremental prompt/message token accounting.

The estimator itself is deliberately lightweight. The ledger prevents unchanged
messages from being re-estimated on every tool-loop rebudget pass while keeping
correctness when message dictionaries are mutated in place.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

from kitt.domain.token_estimator import CalibratedTokenEstimator


@dataclass(frozen=True)
class _MessageEntry:
    role: str
    content: str
    tokens: int


class TokenLedger:
    """Cache token estimates for one evolving execution transcript."""

    def __init__(
        self,
        estimator: CalibratedTokenEstimator | None = None,
        exact_counter: Optional[Callable[[str], Optional[int]]] = None,
    ):
        self.estimator = estimator or CalibratedTokenEstimator()
        # Optional server-exact counter (neutral callable injected by the
        # adapter layer). Used once per distinct whole-request text in
        # estimate_request -- never per message -- with a bounded hash
        # cache; None/exception falls back to the calibrated heuristic.
        self._exact_counter = exact_counter
        self._exact_cache: dict[str, int] = {}
        self.calibration_factor = 1.0
        self._observed = None
        self._system_text = ""
        self._system_tokens = 0
        self._messages: dict[int, _MessageEntry] = {}
        self.reused_entries = 0
        self.recomputed_entries = 0

    def set_exact_counter(
        self, counter: Optional[Callable[[str], Optional[int]]],
    ) -> None:
        self._exact_counter = counter
        self._exact_cache.clear()

    @property
    def has_exact_counter(self) -> bool:
        return self._exact_counter is not None

    def reset(self) -> None:
        self._observed = None
        self._system_text = ""
        self._system_tokens = 0
        self._messages.clear()
        self.reused_entries = 0
        self.recomputed_entries = 0

    def count_text(self, text: str) -> int:
        raw = self.estimator.count_text(text or "").count
        return math.ceil(raw * self.calibration_factor)

    def system_tokens(self, system_prompt: str) -> int:
        text = system_prompt or ""
        if text != self._system_text:
            self._system_text = text
            self._system_tokens = self.count_text(text)
        return self._system_tokens

    def message_tokens(self, messages: Sequence[dict[str, Any]]) -> int:
        return sum(self.message_costs(messages))

    def message_costs(self, messages: Sequence[dict[str, Any]]) -> list[int]:
        costs: list[int] = []
        next_entries: dict[int, _MessageEntry] = {}
        for message in messages:
            role = str(message.get("role", ""))
            content = str(message.get("content", "") or "")
            key = id(message)
            cached = self._messages.get(key)
            if cached and cached.role == role and cached.content == content:
                entry = cached
                self.reused_entries += 1
            else:
                entry = _MessageEntry(
                    role=role,
                    content=content,
                    tokens=self.count_text(content) + 4,
                )
                self.recomputed_entries += 1
            next_entries[key] = entry
            costs.append(entry.tokens)
        self._messages = next_entries
        return costs

    def total_input_tokens(
        self,
        system_prompt: str,
        messages: Sequence[dict[str, Any]],
    ) -> int:
        return self.system_tokens(system_prompt) + self.message_tokens(messages)

    def configure(self, factor: float = 1.0) -> None:
        if not math.isfinite(factor) or not 0.25 <= factor <= 4.0:
            raise ValueError("Invalid model token calibration")
        self.reset()
        self.calibration_factor = factor

    def _exact_request_tokens(
        self, system: str, messages: Sequence[dict[str, Any]], schema: str,
    ) -> Optional[int]:
        if self._exact_counter is None:
            return None
        if any(not isinstance(m.get("content"), (str, type(None)))
               for m in messages):
            return None  # attachments/multimodal parts: heuristic path
        text = "\n".join(
            [system or "", schema or ""]
            + [f"{m.get('role', '')}: {m.get('content') or ''}" for m in messages]
        )
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        cached = self._exact_cache.get(digest)
        if cached is not None:
            return cached
        try:
            count = self._exact_counter(text)
        except Exception:
            return None  # exact counting is best-effort, never fatal
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return None
        # Same per-message framing allowance the heuristic path uses.
        total = count + 4 * len(messages)
        if len(self._exact_cache) >= 32:
            self._exact_cache.pop(next(iter(self._exact_cache)))
        self._exact_cache[digest] = total
        return total

    def estimate_request(self, system: str, messages: Sequence[dict[str, Any]], schema: str = "") -> int:
        exact = self._exact_request_tokens(system, messages, schema)
        if exact is not None:
            return exact
        costs = self.message_costs(messages)
        observed = self._observed
        if observed is not None:
            old_system, old_schema, old_messages, measured = observed
            prefix = tuple((str(m.get("role", "")), str(m.get("content") or "")) for m in messages[:len(old_messages)])
            if system == old_system and schema == old_schema and prefix == old_messages:
                return measured + sum(costs[len(old_messages):])
        return self.system_tokens(system) + self.count_text(schema) + sum(costs)

    def observe_request(self, system: str, messages: Sequence[dict[str, Any]], schema: str, measured: int) -> float:
        if isinstance(measured, bool) or not isinstance(measured, int) or not 0 < measured <= 1_000_000_000:
            raise ValueError("Invalid measured model input usage")
        estimate = self.system_tokens(system) + self.message_tokens(messages) + self.count_text(schema)
        factor = min(4.0, max(0.25, self.calibration_factor * measured / max(1, estimate)))
        self.configure(factor)
        self._observed = (system, schema,
            tuple((str(m.get("role", "")), str(m.get("content") or "")) for m in messages), measured)
        return factor

    def snapshot(self) -> dict[str, int]:
        return {
            "system_tokens": self._system_tokens,
            "message_entries": len(self._messages),
            "reused_entries": self.reused_entries,
            "recomputed_entries": self.recomputed_entries,
        }
