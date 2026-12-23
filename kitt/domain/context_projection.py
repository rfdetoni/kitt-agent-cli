"""Pure, deterministic projection of message history into an input budget."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Sequence

_THINKING = re.compile(r"^\s*<(think|thought)>.*?</\1>\s*", re.DOTALL | re.IGNORECASE)


class ContextBudgetExceeded(ValueError):
    """Mandatory user input and current tool evidence cannot fit."""


@dataclass(frozen=True)
class MessageProjection:
    messages: tuple[dict[str, Any], ...]
    before_tokens: int
    after_tokens: int
    removed_messages: int


def project_messages(
    messages: list[dict[str, Any]], *, fixed_tokens: int,
    max_input_tokens: int, count: Callable[[str], int], message_costs: list[int] | None = None, protected_tail: int = 2, evict_first_consumed_pair: bool = False,
) -> MessageProjection:
    """Preserve first two, latest typed user and live pair; evict whole units.

    Tool proposals and their observations are indivisible. The source ledger
    is never edited. If mandatory content alone is oversized, fail closed.
    """
    costs = list(message_costs) if message_costs is not None else [count(str(message.get("content") or "")) + 4 for message in messages]
    if len(costs) != len(messages):
        raise ValueError("Message cost count does not match history")
    before = fixed_tokens + sum(costs)
    protected = set(range(min(2, len(messages)))) | set(range(max(0, len(messages) - max(2, protected_tail)), len(messages)))
    if (evict_first_consumed_pair and len(messages) > max(3, protected_tail + 1)
            and messages[1].get("role") == "assistant" and messages[2].get("role") == "user"
            and (" result from the host." in str(messages[2].get("content", ""))[:512].casefold()
                 or str(messages[2].get("content", "")).startswith("[KITT TOOL RECEIPT]"))
            and 2 < len(messages) - protected_tail):
        protected.discard(1)
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        content = str(message.get("content") or "")
        if (message.get("role") == "user" and not content.startswith(("[KITT ", "[HOST "))
            and "result from the host" not in content[:512].lower()):
            protected.add(index)
            break
    projected = list(messages)
    for index, message in enumerate(messages):
        if index in protected or message.get("role") != "assistant":
            continue
        content = message.get("content")
        if isinstance(content, str):
            clean = _THINKING.sub("", content).strip()
            if clean != content:
                projected[index] = {**message, "content": clean}
                costs[index] = count(clean) + 4
    used = fixed_tokens + sum(costs)
    removed: set[int] = set()
    index = 0
    while index < len(projected) and used > max_input_tokens:
        unit = [index]
        if (projected[index].get("role") == "assistant" and index + 1 < len(projected)
            and projected[index + 1].get("role") == "user"):
            unit.append(index + 1)
        if not protected.intersection(unit):
            removed.update(unit)
            used -= sum(costs[position] for position in unit)
        index = unit[-1] + 1
    if used > max_input_tokens:
        raise ContextBudgetExceeded("Protected user intent and live tool evidence exceed the model input budget")
    return MessageProjection(tuple(message for index, message in enumerate(projected) if index not in removed),
                             before, used, len(removed))


def compaction_reserve(window_size: int) -> int:
    """Local 8k–32k windows need proportional room for tool results."""
    window = max(1, int(window_size))
    return max(1, window // 4) if window <= 32768 else max(16384, (window * 15 + 99) // 100)


def available_input_tokens(context_window: int, output_reserve: int, framing_margin: int = 0) -> int:
    """Single-subtraction available input budget without double counting."""
    return max(0, int(context_window) - max(0, int(output_reserve)) - max(0, int(framing_margin)))


def pressure_band(occupancy: float) -> str:
    """Classify window occupancy into hysteresis/compaction bands."""
    ratio = float(occupancy)
    if ratio < 0.60:
        return "preserve"
    if ratio < 0.75:
        return "cap_new"
    if ratio < 0.85:
        return "prepare"
    if ratio < 0.95:
        return "compact"
    return "emergency"


def first_divergent_message_index(previous: Sequence[dict[str, Any]], current: Sequence[dict[str, Any]]) -> int | None:
    """Return index of first message whose canonical digest differs, or None when exact prefix."""
    def _digest(msg: dict[str, Any]) -> str:
        return hashlib.sha256(
            json.dumps(msg, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    for idx, (prev_msg, cur_msg) in enumerate(zip(previous, current, strict=False)):
        if _digest(prev_msg) != _digest(cur_msg):
            return idx
    if len(current) < len(previous):
        return len(current)
    return None
