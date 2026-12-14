"""Context lifecycle helpers for consumed host-tool outputs."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from kitt.domain.tokens import TokenCounter
from kitt.domain.redaction import redact as redact_secret_text, redact_value
from kitt.domain.tool_effects import is_file_mutation
from kitt.domain.tool_protocol import parse_tool_call
from kitt.domain.ports import ArtifactStore


_HOST_RESULT_MARKER = " result from the host."
_SUFFIX_MARKER = "\nIf the user's request is now satisfied"
_ARTIFACT_RE = re.compile(r"Artifact ID ([A-Za-z0-9_.:-]+)")


def _excerpt(value: str, max_chars: int) -> str:
    compact = " ".join(value.split())
    if len(compact) <= max_chars:
        return compact
    half = max(0, (max_chars - 5) // 2)
    return compact[:half] + " ... " + compact[-half:]


def compact_executed_tool_calls(
    messages: list[dict[str, Any]], *, store: ArtifactStore | None, workspace_id: str,
    conversation_id: str, turn_id: str | None = None,
    min_tokens: int = 160, max_excerpt_chars: int = 320,
) -> int:
    """Evict only completed mutation calls with a durable recovery locator.

    A host result must immediately follow the call. Pending proposals, malformed
    frames and calls whose artifact cannot be stored remain verbatim. Receipts
    are historical evidence, never executable tool-call frames.
    """
    if store is None or not workspace_id or not conversation_id:
        return 0
    changed = 0
    for index, message in enumerate(messages[:-1]):
        content = message.get("content")
        following = messages[index + 1]
        if (message.get("role") != "assistant" or not isinstance(content, str)
            or content.startswith("[KITT TOOL CALL RECEIPT]")
            or TokenCounter.count_tokens(content) < max(1, min_tokens)
            or following.get("role") != "user"):
            continue
        result = str(following.get("content") or "")
        if _HOST_RESULT_MARKER not in result.partition("\n")[0].casefold() and not result.startswith("[KITT TOOL RECEIPT]"):
            continue
        try:
            call = parse_tool_call(content, explicit_only=True)
        except ValueError:
            continue
        if call is None or not is_file_mutation(*call):
            continue
        name, arguments = call
        operation = arguments.get("operation", name)
        args = arguments.get("arguments", {}) if name == "kitt_runtime" else arguments
        clean_arguments = redact_value(arguments)
        redacted = (redact_secret_text(content) if clean_arguments == arguments else
            json.dumps({"name": name, "arguments": clean_arguments}, ensure_ascii=False))
        digest = hashlib.sha256(redacted.encode("utf-8")).hexdigest()
        try:
            artifact = store.put(workspace_id, redacted, "TOOL_CALL",
                f"Executed {operation} arguments", conversation_id=conversation_id,
                turn_id=turn_id, sensitivity="REDACTED" if redacted != content else "NORMAL",
                metadata={"operation": operation, "sha256": digest, "rehydratable": True})
        except Exception:
            # Retain the original when durable offload fails; never lose evidence.
            continue
        receipt = {"op": operation, "path": redact_secret_text(str(args.get("path", ""))),
            "sha256": digest, "artifact_id": artifact.id, "status": "executed",
            "preview": _excerpt(redacted, max(32, max_excerpt_chars)),
            "recover": "artifacts.hydrate artifact_id, offset, max_bytes"}
        message["content"] = "[KITT TOOL CALL RECEIPT]\n" + json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))
        changed += 1
    return changed


def externalize_large_tool_results(
    messages: list[dict[str, Any]],
    *,
    store: ArtifactStore | None,
    workspace_id: str,
    conversation_id: str,
    turn_id: str | None = None,
    min_tokens: int = 160,
) -> int:
    """Persist consumed host outputs before replacing them with receipts."""
    if store is None or not workspace_id or not conversation_id:
        return 0
    threshold = max(1, int(min_tokens))
    externalized = 0
    for message in messages:
        if message.get("role") != "user":
            continue
        content = str(message.get("content") or "")
        if (
            content.startswith("[KITT TOOL RECEIPT]")
            or _ARTIFACT_RE.search(content)
            or TokenCounter.count_tokens(content) < threshold
        ):
            continue
        first_line, separator, remainder = content.partition("\n")
        marker_at = first_line.casefold().find(_HOST_RESULT_MARKER)
        if marker_at <= 0:
            continue
        tool_name = first_line[:marker_at].strip() or "host_tool"
        redacted_content = redact_secret_text(content)
        redacted_first_line, redacted_separator, redacted_remainder = (
            redacted_content.partition("\n")
        )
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
                    "sha256": hashlib.sha256(
                        redacted_content.encode("utf-8", errors="replace")
                    ).hexdigest(),
                    "rehydratable": True,
                    "redacted": redaction_applied,
                },
            )
        except Exception:
            continue
        suffix = f"Artifact ID {artifact.id}"
        message["content"] = (
            redacted_first_line
            + "\n"
            + suffix
            + (
                "\n" + redacted_remainder
                if redacted_separator
                else ""
            )
        )
        externalized += 1
    return externalized


def compact_consumed_tool_results(
    messages: list[dict[str, Any]],
    *,
    min_tokens: int = 160,
    max_excerpt_chars: int = 320,
) -> int:
    """Replace consumed tool-result messages with deterministic receipts."""
    changed = 0
    threshold = max(1, int(min_tokens))
    excerpt_chars = max(32, int(max_excerpt_chars))
    for message in messages:
        if message.get("role") != "user":
            continue
        content = str(message.get("content") or "")
        if content.startswith("[KITT TOOL RECEIPT]"):
            continue
        first_line, _, remainder = content.partition("\n")
        marker_at = first_line.casefold().find(_HOST_RESULT_MARKER)
        if marker_at <= 0 or TokenCounter.count_tokens(content) < threshold:
            continue
        tool_name = first_line[:marker_at].strip() or "host_tool"
        payload = remainder.split(_SUFFIX_MARKER, 1)[0].strip()
        digest = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()
        artifact = _ARTIFACT_RE.search(content)
        receipt = [
            "[KITT TOOL RECEIPT]",
            f"tool={tool_name}",
            "status=consumed",
            f"sha256={digest}",
            f"original_tokens={TokenCounter.count_tokens(content)}",
        ]
        if artifact:
            receipt.append(f"artifact_id={artifact.group(1)}")
        if payload:
            receipt.append(f"excerpt={_excerpt(payload, excerpt_chars)}")
        message["content"] = "\n".join(receipt)
        changed += 1
    return changed
