from dataclasses import dataclass, field
import json


@dataclass
class ExecutionRequest:
    """Structured request payload sent to the execution model."""

    system_prompt: str
    messages: list[dict[str, str]]
    enabled_tools: list[str]
    tool_definitions: list[dict] = field(default_factory=list)
    max_output_tokens: int = 1200
    estimated_input_tokens: int = 0
    agent_route: str | None = None
    agent_role: str | None = None
    loop_action_budget: int = 4
    context_envelope: dict | None = None
    require_shell_action: bool = False
    tiny_repair_used: bool = False

    def serialized_tool_definitions(self) -> str:
        """Return JSON-encoded tool definitions, cached for the current list identity."""
        defs = self.tool_definitions or []
        key = (id(defs), len(defs))
        cached = self.__dict__.get("_tool_definitions_cache")
        if cached is not None and cached[0] == key[0] and cached[1] == key[1]:
            return cached[2]
        serialized = json.dumps(list(defs), ensure_ascii=False)
        self.__dict__["_tool_definitions_cache"] = (key[0], key[1], serialized)
        return serialized
