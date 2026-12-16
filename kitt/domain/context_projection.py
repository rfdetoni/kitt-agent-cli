"""Pure, deterministic projection of message history into an input budget."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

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
    max_input_tokens: int, count: Callable[[str], int], message_costs: list[int] | None = None,
) -> MessageProjection:
    """Preserve first two, latest typed user and live pair; evict whole units.

    Tool proposals and their observations are indivisible. The source ledger
    is never edited. If mandatory content alone is oversized, fail closed.
    """
    costs = list(message_costs) if message_costs is not None else [count(str(message.get("content") or "")) + 4 for message in messages]
    if len(costs) != len(messages):
        raise ValueError("Message cost count does not match history")
    before = fixed_tokens + sum(costs)
    protected = set(range(min(2, len(messages)))) | set(range(max(0, len(messages) - 2), len(messages)))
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
