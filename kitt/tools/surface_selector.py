from __future__ import annotations

import json
from typing import List

from kitt.domain.entities import ContextPlan


class ToolSurfaceSelector:
    """Expose the canonical runtime; host capabilities authorize its operations."""

    @staticmethod
    def select_tools(plan: ContextPlan) -> List[str]:
        return ["kitt_runtime"] if plan.enabled_tools else []

    @staticmethod
    def measure_definition_tokens(registry, tools: List[str], token_counter) -> int:
        payload = json.dumps(
            registry.get_tool_definitions(tools),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        return token_counter.count_tokens(payload)

    @classmethod
    def compare_surfaces(
        cls,
        registry,
        legacy_tools: List[str],
        token_counter,
    ) -> dict:
        legacy = cls.measure_definition_tokens(
            registry, legacy_tools, token_counter
        )
        compact = cls.measure_definition_tokens(
            registry, ["kitt_runtime"], token_counter
        )
        saved = max(0, legacy - compact)
        return {
            "legacy_tokens": legacy,
            "safe_runtime_tokens": compact,
            "saved_tokens": saved,
            "saved_pct": (saved / legacy * 100.0) if legacy else 0.0,
        }
