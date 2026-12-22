"""Bounded, untrusted source diagnostics for model-visible process receipts."""

from __future__ import annotations

import re
from pathlib import Path, PureWindowsPath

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


_RUST_ERROR = re.compile(r"^error(?:\[(?P<code>[A-Z]\d+)\])?:\s*" + _MESSAGE)
_RUST_LOCATION = re.compile(r"^\s*-->\s+" + _FILE + r":(?P<line>\d{1,8}):(?P<col>\d{1,8})\s*$")
_POINTER = re.compile(r'^\s*File "(?P<file>[^"\r\n]{1,320})", line (?P<line>\d{1,8})(?:,|$)')
_PY_ERROR = re.compile(r"^(?P<code>[\w.]*(?:Error|Exception))(?::\s*(?P<message>.*))?$")


def _location(root: Path, filename: str) -> str | None:
    filename = filename.strip().replace("\\", "/")
    candidate = Path(filename)
    if candidate.is_absolute():
        if not candidate.is_relative_to(root):
            return None
        candidate = candidate.relative_to(root)
    elif PureWindowsPath(filename).drive:
        # Do not misclassify a foreign absolute drive path on POSIX as local.
        return None
    if not candidate.parts or any(
        part in {"..", ".git", ".kitt", ".ssh"} or part.startswith(".env") for part in candidate.parts
    ):
        return None
    return candidate.as_posix()


def _records(lines):
    rust = None
    trace = False
    location = None
    for number, line in enumerate(lines):
        stripped = line.lstrip()
        if not stripped:
            continue
        if match := _RUST_ERROR.match(line):
            rust = (number, match.groupdict())
            continue
        if stripped.startswith("-->") and rust and number - rust[0] <= 5:
            if position := _RUST_LOCATION.match(line):
                yield {**rust[1], **position.groupdict()}
                rust = None
                continue

        if line.startswith("Traceback (most recent call last):"):
            trace, location = True, None
            continue
        if trace:
            if position := _POINTER.match(line):
                location = position.groupdict()
                continue
            if not line[0].isspace():
                if location and (error := _PY_ERROR.match(line)):
                    yield {**location, **error.groupdict()}
                trace, location = False, None

        # Existing one-line compiler patterns always require a source
        # coordinate. Cheaply skip progress/download/ordinary log lines.
        if any(mark in stripped for mark in (":", "(")):
            for pattern in _PATTERNS:
                if match := pattern.match(line):
                    yield match.groupdict()
                    break


def source_diagnostics(stdout: str, stderr: str, root: Path, *, limit: int = 8) -> list[dict]:
    """Extract bounded navigation hints, never reading named files or proving outcomes."""
    root = Path(root)
    limit = min(16, max(0, int(limit)))
    if not limit:
        return []
    found = []
    seen = set()
    for stream in (stderr, stdout):
        raw = str(stream or "")
        # Do not invent a multiline record across the gap in a large log.
        pieces = (raw,) if len(raw) <= 65536 else (raw[:32768].rsplit("\n", 1)[0], raw[-32768:].partition("\n")[2])
        for piece in pieces:
            for fields in _records(normalize_terminal_output(piece).splitlines()):
                file = _location(root, fields["file"])
                if not file:
                    continue
                number, col = int(fields["line"]), int(fields.get("col") or 0)
                if number <= 0:
                    continue
                code = fields.get("code") or ""
                message = redact(fields.get("message") or code or "Compiler reported an error")[:360]
                key = (file, number, col, code, message)
                if key in seen:
                    continue
                seen.add(key)
                found.append({"file": file, "line": number, "col": col or None, "code": code or None, "message": message})
                if len(found) >= limit:
                    return found
    return found
