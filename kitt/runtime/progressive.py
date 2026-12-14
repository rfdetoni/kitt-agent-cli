"""Lossless compact views for repository results sent to models."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from kitt.domain.redaction import redact_value
from kitt.domain.tokens import TokenCounter

_RECOVERY = {
    "operation": "artifacts.hydrate",
    "offset": 0,
    "max_bytes": 32768,
}
_ARTIFACT_ID_PLACEHOLDER = "art_" + "f" * 32


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _compact_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _archive(
    data: Any,
    *,
    artifact_store,
    workspace_id: str,
    conversation_id: str,
    turn_id: str | None,
    operation: str,
):
    if artifact_store is None or not workspace_id or not conversation_id:
        return None
    store = getattr(artifact_store, "store", artifact_store)
    put = getattr(store, "put", None)
    if not callable(put):
        return None
    try:
        redacted = redact_value(data)
        artifact = put(
            workspace_id,
            _dump(redacted),
            "TOOL_RESULT",
            f"Redacted original {operation} result",
            conversation_id=conversation_id,
            turn_id=turn_id,
            sensitivity="REDACTED" if redacted != data else "NORMAL",
            metadata={"operation": operation, "redacted": redacted != data},
        )
    except (OSError, ValueError, TypeError, RecursionError, sqlite3.Error):
        return None
    return artifact


def _recovery(artifact_id: str) -> dict[str, Any]:
    return {
        "operation": _RECOVERY["operation"],
        "arguments": {
            "artifact_id": artifact_id,
            "offset": _RECOVERY["offset"],
            "max_bytes": _RECOVERY["max_bytes"],
        },
        "paging": "Repeat with offset=offset+bytes_returned while has_more.",
    }


def _material_savings(before: int, after: int) -> bool:
    return before > after and (before - after) * 10 >= before


def _lossless_table(data: Any, operation: str) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    key, fields, tag = (
        ("hits", ("path", "line", "column", "text", "before", "after", "score"), "search-table/1")
        if operation == "repo.search"
        else ("entries", ("path", "type", "size"), "list-table/1")
    )
    records = data.get(key)
    if not isinstance(records, list) or not records:
        return None
    if any(not isinstance(row, dict) or set(row) != set(fields) for row in records):
        return None

    metadata = {name: value for name, value in data.items() if name != key}
    rows: list[list[Any]] = []
    view: dict[str, Any] = {
        "$kitt": tag,
        "columns": list(fields),
    }
    if key == "hits":
        paths: list[str] = []
        path_ids: dict[str, int] = {}
        for hit in records:
            path = hit["path"]
            if not isinstance(path, str) or not path:
                return None
            if path not in path_ids:
                path_ids[path] = len(paths)
                paths.append(path)
            rows.append([path_ids[path], *(hit[field] for field in fields[1:])])
        view["paths"] = paths
        view["columns"][0] = "path_id"
    else:
        if any(not isinstance(row["path"], str) or not row["path"] for row in records):
            return None
        rows = [[row[field] for field in fields] for row in records]
    view["rows"] = rows
    view["meta"] = metadata
    return view


def compact_model_result(
    data: Any,
    operation: str,
    *,
    artifact_store,
    workspace_id: str,
    conversation_id: str,
    turn_id: str | None,
) -> tuple[str, dict[str, Any]] | None:
    """Return a lossless table output only when its archived form saves >=10%."""
    view = _lossless_table(data, operation)
    if view is None:
        return None
    try:
        before = TokenCounter.count_tokens(_dump(data))
        view["recovery"] = _recovery(_ARTIFACT_ID_PLACEHOLDER)
        if not _material_savings(before, TokenCounter.count_tokens(_compact_dump(view))):
            return None
    except (TypeError, ValueError, RecursionError):
        return None
    artifact = _archive(
        data,
        artifact_store=artifact_store,
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        turn_id=turn_id,
        operation=operation,
    )
    if artifact is None:
        return None
    view["recovery"] = _recovery(artifact.id)
    try:
        output = _compact_dump(view)
        after = TokenCounter.count_tokens(output)
    except (TypeError, ValueError, RecursionError):
        return None
    if not _material_savings(before, after):
        return None
    saved = before - after
    return output, {
        "artifact_id": artifact.id,
        "raw_estimated_tokens": before,
        "output_estimated_tokens": after,
        "tokens_saved": saved,
        "context_avoidance_tokens": saved,
    }


def apply_progressive_search_view(
    result,
    arguments: dict[str, Any],
    *,
    artifact_store=None,
    workspace_id: str = "",
    conversation_id: str = "",
    turn_id: str | None = None,
):
    """Archive exact redacted search evidence before applying the legacy files view."""
    if not getattr(result, "success", False):
        return result
    view = str(arguments.get("view", "files") or "files").strip().lower()
    if view in {"matches", "detail", "detailed"}:
        return result
    if view not in {"files", "summary"}:
        result.success = False
        result.error = "repo.search view must be 'files' or 'matches'"
        return result

    data = getattr(result, "data", None)
    if not isinstance(data, dict):
        return result
    hits = data.get("hits")
    if not isinstance(hits, list) or not hits or any(not isinstance(hit, dict) for hit in hits):
        return result
    try:
        max_files = max(1, min(int(arguments.get("max_files", 24) or 24), 100))
    except (TypeError, ValueError):
        max_files = 24

    grouped: dict[str, dict[str, Any]] = {}
    for hit in hits:
        path = str(hit.get("path") or "")
        if not path:
            return result
        row = grouped.setdefault(
            path,
            {"path": path, "matches": 0, "best_score": hit.get("score", 0.0), "first_line": hit.get("line")},
        )
        row["matches"] += 1
        score = hit.get("score")
        try:
            if score is not None and float(score) > float(row["best_score"] or 0):
                row["best_score"] = score
        except (TypeError, ValueError):
            pass

    files = sorted(grouped.values(), key=lambda row: (-int(row["matches"]), str(row["path"]).casefold()))
    omitted_files = max(0, len(files) - max_files)
    files = files[:max_files]
    try:
        omitted_matches = max(0, int(data.get("omitted_matches", 0) or 0))
    except (TypeError, ValueError):
        return result
    compact = {
        "query": str(arguments.get("query", arguments.get("pattern", ""))),
        "view": "files",
        "files": files,
        "matched_files": len(grouped),
        "omitted_files": omitted_files,
        "omitted_matches": omitted_matches,
        "meta": {key: value for key, value in data.items() if key != "hits"},
        "hint": "Recover exact original matches with the scoped artifacts.hydrate locator.",
    }
    try:
        before = TokenCounter.count_tokens(_dump(data))
        compact["recovery"] = _recovery(_ARTIFACT_ID_PLACEHOLDER)
        if not _material_savings(before, TokenCounter.count_tokens(_compact_dump(compact))):
            return result
    except (TypeError, ValueError, RecursionError):
        return result
    artifact = _archive(
        data,
        artifact_store=artifact_store,
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        turn_id=turn_id,
        operation="repo.search",
    )
    if artifact is None:
        return result
    compact["recovery"] = _recovery(artifact.id)
    try:
        after = TokenCounter.count_tokens(_compact_dump(compact))
    except (TypeError, ValueError, RecursionError):
        return result
    if not _material_savings(before, after):
        return result

    result.data = compact
    saved = before - after
    try:
        prior_estimate = max(0, int(getattr(result, "tokens_saved", 0) or 0))
    except (TypeError, ValueError):
        prior_estimate = 0
    result.tokens_saved = saved
    metadata = dict(getattr(result, "metadata", {}) or {})
    if prior_estimate:
        metadata["omitted_match_tokens_estimate"] = prior_estimate
    metadata.update({
        "aci_progressive": True,
        "search_view": "files",
        "original_artifact_id": artifact.id,
        "raw_estimated_tokens": before,
        "output_estimated_tokens": after,
        "tokens_saved": saved,
        "context_avoidance_tokens": saved,
    })
    result.metadata = metadata
    return result
