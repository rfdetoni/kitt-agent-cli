"""Effective capability and dispatch policy for external account connections."""
from kitt.llm.providers.acp_agent import ACP_PROVIDERS

EXTERNAL_CONNECTIONS = frozenset({
    "opencode-agent", "chatgpt-plan", "codex-cli", "codex-app-server",
    "google-vertex-adc", *ACP_PROVIDERS,
})
DELEGATION_CONNECTIONS = frozenset({"codex-cli", "codex-app-server", *ACP_PROVIDERS})


def _identities(profile):
    return {(getattr(profile, field, None) or "").strip().lower()
            for field in ("backend", "protocol")}


def external_connection(profile):
    return bool(_identities(profile) & EXTERNAL_CONNECTIONS)


def delegated_connection(profile):
    return bool(_identities(profile) & DELEGATION_CONNECTIONS)


def host_tools_supported(profile):
    if not getattr(profile, "supports_tools", False):
        return False
    if not external_connection(profile):
        return True
    return (getattr(profile, "backend", "") == "chatgpt-plan"
            and (getattr(profile, "protocol", None) or "chatgpt-plan") == "chatgpt-plan")
