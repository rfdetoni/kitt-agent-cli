"""Host-owned coding recovery labels and pure receipt classification."""

from __future__ import annotations

import json
import re

from kitt.domain.shell_facade import (
    is_validation_process, shell_command_script, validation_status_is_ambiguous,
)


_RESOLVE_ENVIRONMENT = re.compile(
    r"permission denied|accessdeniedexception|read-only file system|"
    r"could not (?:resolve|transfer) (?:artifact|dependencies)|"
    r"module(?:notfounderror| not found)|no module named|no such file or directory|"
    r"command not found|network is unreachable|sandbox unavailable|"
    r"temporary failure in name resolution|connection (?:refused|timed out)|"
    r"(?:java_home|jdk).{0,40}(?:not set|not found|invalid)|"
    r"invalid target release|release version \d+ not supported",
    re.IGNORECASE | re.DOTALL,
)

# IDs and their meanings are host-owned. The advisor cannot return commands,
# scopes, edits, new capabilities, or arbitrary instructions to the executor.
RESCUE_HYPOTHESES = {
    "compare_expected_actual": "Compare the failing assertion's expected and actual values, then trace the smallest branch responsible for the difference.",
    "check_test_fixture": "Check the failing test's setup and fixture against the behavior it intends to exercise before editing production code.",
    "check_declaration": "Find the declaration of the unresolved symbol and compare its name and visibility with the failing caller.",
    "check_import": "Compare the unresolved call site's import or package declaration with the verified declaration in the workspace.",
    "compare_types": "Compare the failing call site's argument type with the locally declared parameter or return type.",
    "check_overload": "Check whether the failing call site chose the intended overload before changing any public signature.",
}
RESCUE_OPTIONS = {
    "test_assertion": ("compare_expected_actual", "check_test_fixture"),
    "unresolved_symbol": ("check_declaration", "check_import"),
    "type_mismatch": ("compare_types", "check_overload"),
}
RESCUE_DIAGNOSTICS = {
    "test_assertion": "An authorized test failed with an assertion mismatch.",
    "unresolved_symbol": "An authorized compile failed on a missing source symbol.",
    "type_mismatch": "An authorized compile failed on a source type mismatch.",
}
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def rescue_model_identity(profile) -> str:
    """Different endpoints or :latest spelling do not prove model diversity."""
    return str(getattr(profile, "model", "") or "").strip().casefold().removesuffix(":latest")


def classify_rescue_failure(call, event) -> str | None:
    """Reduce the actual blocking receipt to a fixed diagnostic, never raw output."""
    if call is None or event.success or event.metadata.get("replayed_execution"):
        return None
    name, args = call
    registered = False
    if name == "kitt_runtime":
        if not isinstance(args, dict):
            return None
        operation = args.get("operation")
        if operation in {"project.build", "project.test"}:
            registered = True
            receipt = event.metadata.get("project_verification")
            if not isinstance(receipt, dict) or receipt.get("source") != "registered_project_gate":
                return None
            if event.metadata.get("retry_same_command") is False:
                return "host_blocked"
            if receipt.get("state") != "EXERCISED":
                return None
            args = receipt
        elif operation in {"process.run", "sandbox.run"}:
            args = args.get("arguments")
        else:
            return None
    elif name != "run_command":
        return None
    if not isinstance(args, dict):
        return None
    argv = args.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
        return None
    if event.metadata.get("retry_same_command") is False:
        return "host_blocked"
    if (
        validation_status_is_ambiguous(argv)
        or (registered and shell_command_script(argv) is not None)
        or (not registered and not is_validation_process(argv))
    ):
        return None
    output = str(event.output or "")
    # Large output may be an artifact or an incomplete wrapper. Do not fetch it.
    if len(output) > 16_000:
        return None
    diagnostic = str(event.error or "")[:2_000] + "\n" + output
    if output.startswith("{"):
        try:
            payload = json.loads(output)
        except (ValueError, RecursionError):
            return None
        if isinstance(payload, dict):
            if payload.get("timed_out") or payload.get("cancelled"):
                return "host_blocked"
            diagnostic = str(event.error or "")[:2_000] + "\n" + "\n".join(
                str(payload.get(stream) or "") for stream in ("stdout", "stderr")
            )
    diagnostic = _ANSI.sub("", diagnostic)
    if _RESOLVE_ENVIRONMENT.search(diagnostic):
        return "host_blocked"
    if re.search(r"\bAssertionError\b|\bcomparison failure\b|assertion `[^\n]{1,100}` failed", diagnostic, re.IGNORECASE):
        return "test_assertion"
    if re.search(r"\bcannot find symbol\b|\bTS2304\b", diagnostic, re.IGNORECASE):
        return "unresolved_symbol"
    if re.search(r"\bincompatible types\b|\bmismatched types\b|\bTS2322\b", diagnostic, re.IGNORECASE):
        return "type_mismatch"
    return None


def unique_json_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate advisor fields")
    return result
