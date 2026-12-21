"""Context lifecycle helpers for consumed host-tool outputs."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any

from kitt.domain.tokens import TokenCounter
from kitt.domain.redaction import redact as redact_secret_text, redact_value
from kitt.domain.tool_effects import is_file_mutation
from kitt.domain.tool_protocol import HOST_MESSAGE_MARKER, parse_tool_call
from kitt.domain.ports import ArtifactStore


_HOST_RESULT_MARKER = " result from the host."
_SUFFIX_MARKER = "\nIf the user's request is now satisfied"
_RESULT_RECEIPT = "[KITT TOOL RECEIPT]\n"


def select_economy_tool_receipts(
    messages: Sequence[dict[str, Any]],
    consumed_results: Sequence[dict[str, Any]],
    *,
    min_tokens: int,
    output_budget: int,
    keep_recent: int = 2,
) -> list[dict[str, Any]]:
    """Batch older tool payloads without consuming the model's context ceiling.

    Only results registered by the host and already delivered to the model are
    considered. Normally keep the last two verbatim; under hard pressure the
    caller may archive more consumed successes. Always keep the latest host error.
    Existing receipts can seed factoring without counting against the budget.
    """
    keep_recent = max(0, keep_recent)
    if len(consumed_results) <= keep_recent:
        return []
    active_ids = {id(message) for message in messages}
    active_results = [message for message in consumed_results if id(message) in active_ids]
    latest_error = next(
        (
            message for message in reversed(active_results)
            if _host_result_status(str(message.get("content") or "")) == "error"
        ),
        None,
    )
    candidates = active_results[:-keep_recent] if keep_recent else active_results
    older = [message for message in candidates if message is not latest_error]
    if output_budget <= 0:
        return older
    total = 0
    for message in older:
        content = str(message.get("content") or "")
        if not content.startswith(_RESULT_RECEIPT):
            tokens = TokenCounter.count_tokens(content)
            if tokens >= min_tokens:
                total += tokens
            if total >= output_budget:
                return older
    return []


def _host_result_status(content: str) -> str:
    # Read the fixed host header only; stdout can contain lookalike markers.
    lines = content[:512].split("\n", 3)
    if lines and lines[0] == HOST_MESSAGE_MARKER:
        lines = lines[1:]
    if len(lines) > 1 and lines[0].endswith(_HOST_RESULT_MARKER):
        status = lines[1].removeprefix("HOST_STATUS: ")
        if lines[1] != status and status in {"success", "error"}:
            return status
    return ""


def _excerpt(value: str, max_chars: int) -> str:
    compact = " ".join(value.split())
    if len(compact) <= max_chars:
        return compact
    half = max(0, (max_chars - 5) // 2)
    return compact[:half] + " ... " + compact[-half:]


def _tool_result_preview_source(payload: str) -> str:
    """Strip host status/untrusted wrappers and unpack stdout/stderr JSON for receipt previews."""
    lines = payload.splitlines()
    while lines:
        head = lines[0].lstrip()
        if head.startswith("HOST_STATUS:") or head.startswith("UNTRUSTED_TOOL_OUTPUT:"):
            lines.pop(0)
            continue
        break
    stripped = "\n".join(lines).strip() or payload
    if stripped.lstrip().startswith("{"):
        try:
            parsed = json.loads(stripped)
        except (ValueError, TypeError, RecursionError):
            parsed = None
        if isinstance(parsed, dict) and ("stdout" in parsed or "stderr" in parsed):
            parts: list[str] = []
            rc = parsed.get("returncode")
            if isinstance(rc, int) and rc != 0:
                parts.append(f"rc={rc}")
            stdout = str(parsed.get("stdout") or "").strip()
            stderr = str(parsed.get("stderr") or "").strip()
            if stdout:
                parts.append(stdout)
            if stderr:
                parts.append(f"stderr: {stderr}")
            if parts:
                return "\n".join(parts)
    return stripped


def compact_executed_tool_calls(
    messages: list[dict[str, Any]], *, host_results: Sequence[dict[str, Any]],
    store: ArtifactStore | None, workspace_id: str,
    conversation_id: str, turn_id: str | None = None,
    min_tokens: int = 160, max_excerpt_chars: int = 320,
    shell_wire: bool = False,
) -> int:
    """Evict only completed mutation calls with a durable recovery locator.

    A host result must immediately follow the call. Pending proposals, malformed
    frames and calls whose artifact cannot be stored remain verbatim. Receipts
    are historical evidence, never executable tool-call frames.
    """
    if store is None or not workspace_id or not conversation_id:
        return 0
    eligible = {id(result) for result in host_results}
    changed = 0
    for index, message in enumerate(messages[:-1]):
        content = message.get("content")
        following = messages[index + 1]
        if (message.get("role") != "assistant" or not isinstance(content, str)
            or content.startswith("[KITT TOOL CALL RECEIPT]")
            or TokenCounter.count_tokens(content) < max(1, min_tokens)
            or following.get("role") != "user" or id(following) not in eligible):
            continue
        result = str(following.get("content") or "")
        if _HOST_RESULT_MARKER not in result[:512].casefold() and not result.startswith("[KITT TOOL RECEIPT]"):
            continue
        try:
            if shell_wire:
                # Only a confirmed shell execution is eligible. Shell syntax
                # does not reveal whether an action mutated a file.
                if not result.startswith(("kitt_runtime result from the host.\nHOST_STATUS: success\n",
                                          HOST_MESSAGE_MARKER + "\nkitt_runtime result from the host.\nHOST_STATUS: success\n")):
                    continue
                from kitt.domain.shell_facade import parse_shell_response
                action = parse_shell_response(content)
                if isinstance(action, str):
                    continue
                call = ("kitt_runtime", {"operation": action.operation, "arguments": action.arguments})
            else:
                call = parse_tool_call(content, explicit_only=True)
        except ValueError:
            continue
        if call is None or (not shell_wire and not is_file_mutation(*call)):
            continue
        name, arguments = call
        operation = arguments.get("operation", name)
        args = arguments.get("arguments", {}) if name == "kitt_runtime" else arguments
        clean_arguments = redact_value(arguments)
        redacted = (redact_secret_text(content) if clean_arguments == arguments else
            json.dumps({"name": name, "arguments": clean_arguments}, ensure_ascii=False))
        digest = hashlib.sha256(redacted.encode("utf-8")).hexdigest()
        receipt = {"op": operation, "path": redact_secret_text(str(args.get("path", ""))),
            "sha256": digest, "artifact_id": "art_" + "0" * 32, "status": "executed",
            "preview": _excerpt(redacted, max(32, max_excerpt_chars)),
            "recover": ("Original action retained by host"
                        if shell_wire else "artifacts.hydrate artifact_id, offset, max_bytes")}
        if shell_wire and TokenCounter.count_tokens(
            "[KITT TOOL CALL RECEIPT]\n" + json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))
        ) >= TokenCounter.count_tokens(content):
            continue
        try:
            artifact = store.put(workspace_id, redacted, "TOOL_CALL",
                f"Executed {operation} arguments", conversation_id=conversation_id,
                turn_id=turn_id, sensitivity="REDACTED" if redacted != content else "NORMAL",
                metadata={"operation": operation, "sha256": digest, "rehydratable": True})
        except Exception:
            # Retain the original when durable offload fails; never lose evidence.
            continue
        receipt["artifact_id"] = artifact.id
        message["content"] = "[KITT TOOL CALL RECEIPT]\n" + json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))
        changed += 1
    return changed


def compact_consumed_tool_results(
    messages: list[dict[str, Any]],
    *,
    host_results: Sequence[dict[str, Any]],
    store: ArtifactStore | None,
    workspace_id: str,
    conversation_id: str,
    turn_id: str | None = None,
    min_tokens: int = 160,
    max_excerpt_chars: int = 320,
    shell_wire: bool = False,
) -> int:
    """Persist before eviction; factor only identical, already-consumed evidence.

    Tool output is never a trusted artifact locator. Each new receipt gets its
    own durable reference, including duplicates. Reads still execute normally;
    equivalence is based on their returned content, never on cached arguments.
    """
    if store is None or not workspace_id or not conversation_id:
        return 0
    threshold = max(1, int(min_tokens))
    excerpt_chars = max(32, int(max_excerpt_chars))
    changed = 0
    eligible = {id(result) for result in host_results}
    seen: dict[tuple[str, str, str], str] = {}
    for message in messages:
        if message.get("role") != "user" or id(message) not in eligible:
            continue
        content = str(message.get("content") or "")
        if content.startswith(_RESULT_RECEIPT):
            if len(content) > 32768:
                continue
            try:
                receipt = json.loads(content[len(_RESULT_RECEIPT):])
            except (ValueError, TypeError, RecursionError):
                continue
            # Existing receipts only seed preview factoring. They never grant
            # authority or replace the new result's own persisted artifact.
            if isinstance(receipt, dict) and all(isinstance(receipt.get(key), str)
                for key in ("tool", "sha256", "preview", "artifact_id")):
                seen[(receipt["tool"], receipt["sha256"], receipt["preview"])] = receipt["artifact_id"]
            continue
        original_tokens = TokenCounter.count_tokens(content)
        if original_tokens < threshold:
            continue
        # Host framing is "<tool> result from the host." optionally preceded
        # by the synthetic-host marker line (``_host_tool_prefix``). Accept
        # exactly those two shapes; anything else stays verbatim.
        framing, _, rest = content.partition("\n")
        if framing == HOST_MESSAGE_MARKER:
            framing, _, rest = rest.partition("\n")
        marker_at = framing.casefold().find(_HOST_RESULT_MARKER)
        if marker_at <= 0 or framing[marker_at + len(_HOST_RESULT_MARKER):].strip():
            continue
        tool_name = framing[:marker_at].strip()
        if not tool_name or any(char.isspace() for char in tool_name):
            continue
        redacted_content = redact_secret_text(content)
        payload = redact_secret_text(rest).split(_SUFFIX_MARKER, 1)[0].strip()
        digest = hashlib.sha256(redacted_content.encode("utf-8", errors="replace")).hexdigest()
        preview = _excerpt(_tool_result_preview_source(payload), excerpt_chars)
        identity = (tool_name, digest, preview)
        receipt = {"tool": tool_name, "sha256": digest,
            "artifact_id": "art_" + "0" * 32,
            "recover": (
                "Original output retained by host"
                if shell_wire
                else "artifacts.hydrate"
            )}
        status = _host_result_status(content)
        if status:
            receipt["status"] = status
        if identity in seen:
            receipt["same_as"] = seen[identity]
        else:
            receipt["preview"] = preview

        def render() -> str:
            return _RESULT_RECEIPT + json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))

        # Small results can cost more as receipts; do not archive those merely
        # to discover that their replacement would not provide useful progress.
        if TokenCounter.count_tokens(render()) * 10 > original_tokens * 9:
            continue
        redaction_applied = redacted_content != content
        try:
            artifact = store.put(
                workspace_id,
                redacted_content,
                "TOOL_RESULT",
                f"Consumed output from {tool_name}",
                conversation_id=conversation_id,
                turn_id=turn_id,
                sensitivity="REDACTED" if redaction_applied else "NORMAL",
                metadata={
                    "tool": tool_name,
                    "sha256": digest,
                    "rehydratable": True,
                    "redacted": redaction_applied,
                },
            )
            if not isinstance(artifact.id, str) or not artifact.id:
                continue
        except Exception:
            continue
        receipt["artifact_id"] = artifact.id
        rendered = render()
        if TokenCounter.count_tokens(rendered) * 10 > original_tokens * 9:
            continue
        message["content"] = rendered
        if identity not in seen:
            seen[identity] = artifact.id
        changed += 1
    return changed
