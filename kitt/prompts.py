"""System prompts and provider-bound prompt normalization."""

_CONTEXT_SUMMARY_PREFIX = "Prepare a short technical context for another model to answer the task."
_COMPACTION_SUMMARY_PREFIX = "Compress prior coding-session history into durable technical state."

CONTEXT_SUMMARY_SYSTEM = (
    f"{_CONTEXT_SUMMARY_PREFIX} "
    "Use only facts from the project map. Cite relevant files, components, and relationships. "
    "Do not answer the task, do not use or request host tools, do not use agent identity, and do not expose reasoning. "
    "Return only the context summary. Maximum: 12 lines."
)

CONTEXT_SUMMARY_USER_TEMPLATE = (
    "Task:\n{prompt}\n\nProject map:\n{context_map}"
)

COMPACTION_SUMMARY_SYSTEM = (
    f"{_COMPACTION_SUMMARY_PREFIX} "
    "Preserve concrete decisions, constraints, file paths, errors, completed work, "
    "validation outcomes, and unresolved next steps. Remove repetition and transient chatter. "
    "Do not invent facts, do not request tools, and do not expose reasoning. "
    "Return only the summary."
)

COMPACTION_SUMMARY_USER_TEMPLATE = "History to compact:\n{history}"

AGENT_EXECUTION_PERSONA = (
    "Follow the user request and host policy. For requested changes, use only this turn's "
    "tools and arguments; claim actions only after host confirmation."
)
CONCISE_PERSONA = "Answer the user's request directly."

# Backwards-compatible aliases for callers that import the old names.  These are
# branding aliases only; neither string contains nor depends on the KITT name.
KITT_AGENT_PERSONA = AGENT_EXECUTION_PERSONA
KITT_CONCISE_PERSONA = CONCISE_PERSONA

_LEGACY_NAMED_AGENT_PREFIXES = (
    "You are K.I.T.T., the autonomous coding agent. Answer in one direct, concise sentence. Do not expose reasoning.",
    "You are K.I.T.T., an autonomous coding agent.",
)


def normalize_execution_system_prompt(system_prompt: str | None) -> str | None:
    """Make execution behavior depend on capabilities, never on the agent name.

    Context-summary calls are canonicalized before tool-contract handling so an
    accidentally appended Tool Contract can never promote a summary subcall to
    an execution-agent turn. Tool-enabled execution turns still receive the
    neutral execution-agent contract. Legacy name-addressed chat prompts without
    a tool contract are normalized back to the ordinary concise persona so
    mentioning "KITT" cannot change routing, autonomy, or tool behavior at the
    provider boundary.
    """
    if not system_prompt:
        return system_prompt

    text = system_prompt.strip()
    if text.startswith(_CONTEXT_SUMMARY_PREFIX):
        return CONTEXT_SUMMARY_SYSTEM
    if text.startswith(_COMPACTION_SUMMARY_PREFIX):
        return COMPACTION_SUMMARY_SYSTEM

    tool_marker = "Tool Contract:"
    if tool_marker in text:
        _prefix, contract_and_context = text.split(tool_marker, 1)
        return f"{AGENT_EXECUTION_PERSONA}\n\n{tool_marker}{contract_and_context}".strip()

    for prefix in _LEGACY_NAMED_AGENT_PREFIXES:
        if text.startswith(prefix):
            remainder = text[len(prefix):].lstrip()
            return (
                f"{CONCISE_PERSONA}\n\n{remainder}".strip()
                if remainder
                else CONCISE_PERSONA
            )

    return text
