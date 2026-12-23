"""Default network egress for host-created autonomous development only."""
from __future__ import annotations

import os

from kitt.security.capabilities import CAP_PROCESS_RUN, CAP_REPO_WRITE


def autonomous_network_disabled(processor) -> bool:
    config = getattr(processor, "config", None)
    privacy = getattr(getattr(processor, "egress_policy", None), "mode",
                      getattr(config, "privacy_mode", "hybrid_redacted"))
    return (
        privacy in {"offline", "local_only"}
        or not getattr(config, "autonomous_shell_network", True)
        or os.environ.get("KITT_AUTOPILOT_DELEGATE_NETWORK", "true").lower() != "true"
    )


def autonomous_network_allowed(processor, capabilities) -> bool:
    autonomy = getattr(getattr(getattr(processor, "registry", None), "policy", None), "autonomy", None)
    return (
        getattr(autonomy, "level", None) == "autonomous"
        and getattr(autonomy, "allow_file_write_auto", True)
        and getattr(autonomy, "allow_run_command_auto", True)
        and {CAP_PROCESS_RUN, CAP_REPO_WRITE} <= set(capabilities)
        and not autonomous_network_disabled(processor)
    )
