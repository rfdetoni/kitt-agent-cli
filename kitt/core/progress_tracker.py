"""Normalize progress evidence only; never apply these transformations to tool identity."""
from __future__ import annotations

import re
from collections import deque


_TIMESTAMP = re.compile(
    r"\b20\d\d-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:?\d\d)?\b"
)


def normalize_progress_arguments(operation: str, arguments: object) -> object:
    """Normalize equivalent observational args without changing tool execution."""
    if not isinstance(arguments, dict):
        return arguments
    result = dict(arguments)
    for key in ("path", "file"):
        path = result.get(key)
        if isinstance(path, str):
            normalized = path.replace("\\", "/")
            while normalized.startswith("./"):
                normalized = normalized[2:]
            result[key] = normalized
    if operation in {"repo.search", "search"}:
        query = result.get("query")
        if isinstance(query, str):
            query = query.strip()
            # Do not reorder phrases, boolean expressions or regexes.
            if re.fullmatch(r"[\w-]+(?:\s+[\w-]+)*", query):
                result["query"] = " ".join(sorted(term.casefold() for term in query.split()))
    return result


def normalize_failure_diagnostic(value: object) -> str:
    """Discard transient timestamps only in failed progress comparisons."""
    return _TIMESTAMP.sub("<timestamp>", str(value or "").strip())


CROSS_TURN_STALL_REASON = (
    "No progress across turns: repeated unchanged host outcomes for this contract item. "
    "Resolve the reported blocker or change the workspace before resuming."
)


class CrossTurnProgress:
    """A bounded window of host receipt digests for one contract item."""

    _WINDOW = 8

    def __init__(self, records: object = None):
        self._records: deque[tuple[str, str, str, str]] = deque(maxlen=self._WINDOW)
        if isinstance(records, list):
            for record in records[-self._WINDOW:]:
                if (
                    isinstance(record, list)
                    and len(record) == 4
                    and all(isinstance(value, str) and len(value) <= 128 for value in record)
                ):
                    self._records.append(tuple(record))

    def clear(self) -> None:
        self._records.clear()

    def snapshot(self) -> list[list[str]]:
        return [list(record) for record in self._records]

    def refresh_failure(self, observation: str, failure: str) -> None:
        """New positive evidence can supersede the corresponding negative streak."""
        if any(digest == observation for _, _, digest, _ in self._records):
            return
        current = [record for record in self._records if record[3] != failure]
        self._records.clear()
        self._records.extend(current)

    def observe(
        self,
        turn_id: str,
        action: str,
        outcome: str | None,
        failure: str | None,
    ) -> bool:
        if outcome is None:
            # A successful non-observational action may change any evidence.
            self.clear()
            return False

        # A fresh result for this exact action supersedes its prior evidence;
        # do not count old outcomes if a file or environment changed externally.
        if any(key == action and digest != outcome for _, key, digest, _ in self._records):
            current = [r for r in self._records if r[1] != action]
            self._records.clear()
            self._records.extend(current)
        self._records.append((turn_id, action, outcome, failure or ""))

        matches = [
            turn for turn, _, digest, error in self._records
            if digest == outcome or (failure and error == failure)
        ]
        return len(matches) >= 3 and any(turn != turn_id for turn in matches)
