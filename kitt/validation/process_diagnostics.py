"""Bounded, untrusted source diagnostics for model-visible process receipts."""

from __future__ import annotations

import re
from pathlib import Path

from kitt.domain.redaction import redact
from kitt.runtime.output_retention import normalize_terminal_output

_FILE = r"(?P<file>(?:[A-Za-z]:)?[^:\r\n]{1,320}?\.[A-Za-z0-9]{1,12})"
_MESSAGE = r"(?P<message>\S[^\r\n]{0,1000})"
_PATTERNS = (
    re.compile(r"^\s*\[(?:ERROR|FATAL)\]\s+" + _FILE + r":\[(?P<line>\d{1,8}),(?P<col>\d{1,8})\]\s*" + _MESSAGE),
    re.compile(r"^\s*" + _FILE + r"\((?P<line>\d{1,8}),(?P<col>\d{1,8})\):\s*(?:error|warning)\s+(?P<code>TS\d+):\s*" + _MESSAGE),
    re.compile(r"^\s*" + _FILE + r":(?P<line>\d{1,8})(?::(?P<col>\d{1,8}))?:\s+(?:error|fatal error)\s*(?P<code>[A-Za-z]+\d+)?\s*:\s*" + _MESSAGE),
    re.compile(r"^\s*e:\s+(?:file://)?" + _FILE + r":(?P<line>\d{1,8}):(?P<col>\d{1,8})\s*" + _MESSAGE),
    re.compile(r"^\s*" + _FILE + r":(?P<line>\d{1,8}):\s+(?P<code>\w*(?:Error|Exception))\b:?\s*(?P<message>[^\r\n]{0,1000})"),
)


def source_diagnostics(stdout: str, stderr: str, root: Path, *, limit: int = 8) -> list[dict]:
    """Extract navigation hints without reading named files or proving outcomes."""
    root = Path(root)
    found = []
    seen = set()
    for stream in (stderr, stdout):
        raw = str(stream or "")
        # Prefer the tail for compiler summaries but retain early failures too.
        bounded = raw if len(raw) <= 65536 else raw[:32768] + "\n" + raw[-32768:]
        for line in normalize_terminal_output(bounded).splitlines():
            match = next((value for pattern in _PATTERNS if (value := pattern.match(line))), None)
            if match is None:
                continue
            fields = match.groupdict()
            candidate = Path(fields["file"].strip())
            if candidate.is_absolute():
                if not candidate.is_relative_to(root):
                    continue
                candidate = candidate.relative_to(root)
            if ".." in candidate.parts or not candidate.parts or candidate.parts[0] in {".git", ".kitt", ".ssh"}:
                continue
            file, number, col = str(candidate), int(fields["line"]), int(fields.get("col") or 0)
            message = redact(fields["message"] or fields.get("code") or "Compiler reported an error")[:360]
            code = fields.get("code") or ""
            key = (file, number, col, code, message)
            if key in seen:
                continue
            seen.add(key)
            found.append({"file": file, "line": number, "col": col or None, "code": code or None, "message": message})
            if len(found) >= limit:
                return found
    return found
