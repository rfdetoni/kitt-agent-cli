"""Bounded read/search deduplication and loop suppression."""
from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from dataclasses import dataclass
from threading import RLock
from typing import Any


@dataclass
class RetrievalEntry:
    fingerprint: str
    first_tokens: int
    handles: list[str]
    repeats: int
    last_seen: float
    generation: int


@dataclass
class _FileRangeEntry:
    ranges: list[tuple[int, int]]
    last_seen: float
    generation: int
    repeats: int = 0


def merge_line_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping or adjacent 1-based inclusive line intervals."""
    normalized = sorted((min(int(s), int(e)), max(int(s), int(e))) for s, e in intervals)
    if not normalized:
        return []
    merged: list[tuple[int, int]] = [normalized[0]]
    for start, end in normalized[1:]:
        cur_start, cur_end = merged[-1]
        if start <= cur_end + 1:
            merged[-1] = (cur_start, max(cur_end, end))
        else:
            merged.append((start, end))
    return merged


def _read_range_info(
    operation: str, arguments: dict[str, Any], metadata: dict[str, Any]
) -> tuple[str, str, int, int] | None:
    if operation != "repo.read":
        return None
    if (
        arguments.get("count_lines")
        or arguments.get("around_symbol")
        or arguments.get("tail_lines") is not None
        or arguments.get("start_byte") is not None
        or metadata.get("partial_line_truncated")
        or metadata.get("file_prefix_only")
    ):
        return None
    path = str(metadata.get("path") or arguments.get("path") or "")
    file_hash = str(metadata.get("full_file_hash") or "")
    start_line = metadata.get("start_line")
    end_line = metadata.get("end_line")
    if (
        not path
        or not file_hash
        or isinstance(start_line, bool)
        or isinstance(end_line, bool)
        or not isinstance(start_line, int)
        or not isinstance(end_line, int)
        or start_line < 1
        or start_line > end_line
    ):
        return None
    return path, file_hash, start_line, end_line


class RetrievalGuard:
    """Collapse unchanged repeated retrievals without serving stale cached content.

    The underlying operation still executes, so current content/index state is
    observed before deduplication. This deliberately trades a small amount of I/O
    for correctness: external edits are never hidden by a stale cache.
    """

    def __init__(self, max_entries: int = 256, ttl_seconds: float = 900.0):
        self.max_entries = max(32, int(max_entries))
        self.ttl_seconds = max(30.0, float(ttl_seconds))
        self._entries: OrderedDict[str, RetrievalEntry] = OrderedDict()
        self._file_ranges: OrderedDict[tuple[str, str], _FileRangeEntry] = OrderedDict()
        self._generation = 0
        # repo.batch_read invokes concurrent reads on this shared runtime.
        self._lock = RLock()

    @staticmethod
    def _tokens(value: Any) -> int:
        payload = json.dumps(
            value, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":")
        ).encode("utf-8")
        return (len(payload) + 3) // 4

    @staticmethod
    def _key(operation: str, arguments: dict[str, Any]) -> str:
        normalized = {
            key: value
            for key, value in arguments.items()
            if key not in {"force_refresh", "max_tokens", "token_budget"}
        }
        raw = json.dumps(
            [operation, normalized],
            ensure_ascii=False,
            sort_keys=True,
            default=str,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _fingerprint(data: Any, metadata: dict[str, Any]) -> str:
        strong = (
            metadata.get("full_file_hash")
            or metadata.get("content_hash")
            or metadata.get("index_generation")
        )
        if strong:
            return str(strong)
        raw = json.dumps(
            data, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def invalidate(self) -> None:
        with self._lock:
            self._generation += 1
            self._entries.clear()
            self._file_ranges.clear()

    def _prune_map(self, mapping: OrderedDict[Any, Any], now: float) -> None:
        expired = [
            key
            for key, entry in mapping.items()
            if now - entry.last_seen > self.ttl_seconds
        ]
        for key in expired:
            mapping.pop(key, None)
        while len(mapping) > self.max_entries:
            mapping.popitem(last=False)

    def _prune(self, now: float) -> None:
        self._prune_map(self._entries, now)
        self._prune_map(self._file_ranges, now)

    def _collapse_stub(
        self,
        result,
        metadata: dict[str, Any],
        operation: str,
        repeats: int,
        handles: list[str],
        current_tokens: int,
        *,
        extra_meta: dict[str, Any] | None = None,
    ):
        stub = {
            "deduplicated": True,
            "unchanged": True,
            "repeat": repeats,
            "operation": operation,
            "context_handles": handles,
            "hint": (
                "Use the previous result/handle. Pass force_refresh=true only "
                "when an external change is expected."
            ),
        }
        stub_tokens = self._tokens(stub)
        saved = max(0, current_tokens - stub_tokens)
        result.data = stub
        result.tokens_saved = int(getattr(result, "tokens_saved", 0) or 0) + saved
        metadata.update(
            {
                "deduplicated": True,
                "repeat_count": repeats,
                "raw_estimated_tokens": max(
                    int(metadata.get("raw_estimated_tokens", 0) or 0),
                    current_tokens,
                ),
                "output_estimated_tokens": stub_tokens,
                "tokens_saved": int(metadata.get("tokens_saved", 0) or 0) + saved,
                "context_avoidance_tokens": int(
                    metadata.get("context_avoidance_tokens", 0) or 0
                ) + saved,
            }
        )
        if extra_meta:
            metadata.update(extra_meta)
        result.metadata = metadata
        return result

    def _observe_read_range(
        self,
        operation: str,
        arguments: dict[str, Any],
        result,
        metadata: dict[str, Any],
        current_tokens: int,
        now: float,
    ) -> bool:
        info = _read_range_info(operation, arguments, metadata)
        if info is None:
            return False
        path, file_hash, start_line, end_line = info
        range_key = (path, file_hash)
        range_entry = self._file_ranges.get(range_key)
        if range_entry is not None and range_entry.generation == self._generation:
            covering = next(
                ((s, e) for s, e in range_entry.ranges if s <= start_line and end_line <= e),
                None,
            )
            if covering is not None:
                range_entry.repeats += 1
                range_entry.last_seen = now
                self._file_ranges.move_to_end(range_key)
                s, e = covering
                self._collapse_stub(
                    result,
                    metadata,
                    operation,
                    range_entry.repeats,
                    [f"ctx:file:{path}:{s}-{e}"],
                    current_tokens,
                    extra_meta={"covered_by_range": [s, e]},
                )
                return True
            range_entry.ranges = merge_line_intervals([*range_entry.ranges, (start_line, end_line)])
            range_entry.last_seen = now
            self._file_ranges.move_to_end(range_key)
        else:
            self._file_ranges[range_key] = _FileRangeEntry(
                ranges=[(start_line, end_line)],
                last_seen=now,
                generation=self._generation,
            )
            self._file_ranges.move_to_end(range_key)
        return False

    def observe(self, operation: str, arguments: dict[str, Any], result):
        # Keep generation, eviction and repeat counters atomic across batch workers.
        with self._lock:
            return self._observe_locked(operation, arguments, result)

    def _observe_locked(self, operation: str, arguments: dict[str, Any], result):
        if not getattr(result, "success", False):
            return result
        if arguments.get("force_refresh"):
            return result

        now = time.monotonic()
        self._prune(now)
        key = self._key(operation, arguments)
        metadata = dict(getattr(result, "metadata", {}) or {})
        fingerprint = self._fingerprint(getattr(result, "data", None), metadata)
        current_tokens = self._tokens(getattr(result, "data", None))
        entry = self._entries.get(key)

        if (
            entry is None
            or entry.generation != self._generation
            or entry.fingerprint != fingerprint
        ):
            if self._observe_read_range(
                operation, arguments, result, metadata, current_tokens, now
            ):
                self._prune(now)
                return result
            self._entries[key] = RetrievalEntry(
                fingerprint=fingerprint,
                first_tokens=current_tokens,
                handles=list(getattr(result, "context_handles", []) or []),
                repeats=1,
                last_seen=now,
                generation=self._generation,
            )
            self._entries.move_to_end(key)
            self._prune(now)
            return result

        entry.repeats += 1
        entry.last_seen = now
        self._entries.move_to_end(key)
        self._collapse_stub(
            result,
            metadata,
            operation,
            entry.repeats,
            entry.handles,
            current_tokens,
        )

        if entry.repeats >= 4:
            result.success = False
            result.error = (
                f"Repeated unchanged {operation} loop detected "
                f"({entry.repeats} identical retrievals). Reuse the prior "
                "context handle or change the query/range."
            )
        return result
