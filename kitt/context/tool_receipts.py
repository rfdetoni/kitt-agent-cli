"""Context lifecycle helpers for consumed host-tool outputs."""
from __future__ import annotations

import hashlib
import re
from typing import Any

from kitt.context_filter.prompt_budget import TokenCounter
from kitt.history.redaction import redact as redact_secret_text


_HOST_RESULT_MARKER = " result from the host."
_SUFFIX_MARKER = "\nIf the user's request is now satisfied"
_ARTIFACT_RE = re.compile(r"Artifact ID ([A-Za-z0-9_.:-]+)")


def _excerpt(value: str, max_chars: int) -> str:
    compact = " ".join(value.split())
    if len(compact) <= max_chars:
        return compact
    return compact[: max(0, max_chars - 3)].rstrip() + "..."


def externalize_large_tool_results(
    messages: list[dict[str, Any]],
    *,
    store: Any,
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
        ):
            continue
        first_line, separator, remainder = content.partition("\n")
        marker_at = first_line.casefold().find(_HOST_RESULT_MARKER)
        if marker_at <= 0 or TokenCounter.count_tokens(content) < threshold:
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


def mobile_context_under_pressure(used: int, available: int) -> bool:
    """Reserve room for the next host result without rewriting a healthy prefix."""
    return available > 0 and used >= max(1, available * 3 // 4)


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
        if marker_at <= 0:
            continue
        original_tokens = TokenCounter.count_tokens(content)
        if original_tokens < threshold:
            continue
        tool_name = first_line[:marker_at].strip() or "host_tool"
        payload = remainder.split(_SUFFIX_MARKER, 1)[0].strip()
        host_status = next((line for line in remainder.split("\n", 4)[:4]
                            if line in {"HOST_STATUS: success", "HOST_STATUS: error"}), None)
        digest = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()
        artifact = _ARTIFACT_RE.search(content)
        receipt = [
            "[KITT TOOL RECEIPT]",
            f"tool={tool_name}",
            "status=consumed",
            f"sha256={digest}",
            f"original_tokens={original_tokens}",
        ]
        if host_status:
            receipt.append(host_status)
        if artifact:
            receipt.append(f"artifact_id={artifact.group(1)}")
        if payload:
            receipt.append(f"excerpt={_excerpt(payload, excerpt_chars)}")
        replacement = "\n".join(receipt)
        if TokenCounter.count_tokens(replacement) >= original_tokens:
            continue
        message["content"] = replacement
        changed += 1
    return changed


class ReadResultDeduplicator:
    """Bounded, turn-local transcript optimization, never an execution cache.

    Register only successful, complete host reads after policy and execution.
    The newest full payload remains present; previous identical results may
    omit their duplicate excerpt. No credentials or file contents are indexed.
    """

    def __init__(self, limit: int = 64):
        self.limit = max(1, min(256, int(limit)))
        self._seen: dict[str, tuple[str, int]] = {}

    def record(self, messages: list[dict[str, Any]], identity: str, output: str,
               *, complete: bool = True) -> bool:
        if not complete or not messages or len(output) < 320:
            return False
        latest = len(messages) - 1
        content = str(messages[latest].get("content") or "")
        if messages[latest].get("role") != "user" or not content.startswith(
            ("kitt_runtime result from the host.\nHOST_STATUS: success\n",
             "read_file result from the host.\nHOST_STATUS: success\n",
             "list_files result from the host.\nHOST_STATUS: success\n")
        ):
            return False
        key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        digest = hashlib.sha256(output.encode("utf-8")).hexdigest()
        old = self._seen.pop(key, None)
        changed = False
        if old is not None:
            old_digest, index = old
            if old_digest == digest and 0 <= index < latest:
                previous = messages[index]
                previous_content = str(previous.get("content") or "")
                # Keep artifact references and protocol envelopes intact. Only
                # replace our own consumed-result receipt, not arbitrary text.
                if (previous.get("role") == "user"
                        and previous_content.startswith("[KITT TOOL RECEIPT]\n")
                        and not _ARTIFACT_RE.search(previous_content)
                        and "\nartifact_id=" not in previous_content
                        and "\nexcerpt=" in previous_content):
                    header = previous_content.split("\nexcerpt=", 1)[0]
                    replacement = header + "\nDuplicate successful read: identical payload in a later host result."
                    if len(replacement) < len(previous_content):
                        previous["content"] = replacement
                        changed = True
        self._seen[key] = (digest, latest)
        if len(self._seen) > self.limit:
            self._seen.pop(next(iter(self._seen)))
        return changed
