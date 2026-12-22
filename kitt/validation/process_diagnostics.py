"""Bounded, untrusted source diagnostics for model-visible process receipts."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path, PureWindowsPath

from kitt.domain.redaction import redact
from kitt.runtime.output_retention import normalize_terminal_output
from kitt.security.path_policy import PathPolicy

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


def diagnostic_read_scope(registry, security_context):
    """Read enrichment is optional and never buys or prompts for permission."""
    from kitt.security.capabilities import CAP_REPO_READ

    policy = getattr(registry, "policy", None)
    root = getattr(registry, "root_path", None)
    if policy is None or root is None or CAP_REPO_READ not in getattr(security_context, "capabilities", ()):
        return None
    path_policy = PathPolicy(root)

    def allowed(path):
        if Path(path).is_absolute():
            return False
        try:
            security_context.assert_path_allowed(path)
        except PermissionError:
            return False
        safe, target, _ = path_policy.validate_path(path)
        # The index and scoped read use the original relative key. Never
        # authorize an alias whose canonical target is a different key.
        if not safe or target != path_policy.root_path / path:
            return False
        return policy.evaluate_tool(
            "read_file", {"path": path}, origin=security_context.origin,
            conversation_id=security_context.conversation_id, workspace_id=security_context.workspace_id,
            executable_identity=f"{security_context.principal_type}:{security_context.principal_id}",
        ) == "ALLOW"
    return allowed


def _causal_context(index, file, line, allowed):
    if not allowed(file):
        return None
    lookup = index.diagnostic_index_slice(file, line)
    if lookup is None:
        return None
    span = lookup["span"]
    # A diagnostic coordinate is untrusted; read only after policy and only
    # through the workspace filesystem. Refuse stale indexed ranges.
    data = index.workspace_fs.read(file, max_bytes=128 * 1024)
    if not data.complete or data.sha256 != span["content_hash"]:
        return None
    lines = data.content.decode("utf-8").splitlines()
    start = max(span["start_line"], line - 2)
    end = min(span["end_line"], line + 2, len(lines))
    if not 1 <= start <= line <= end:
        return None
    context = {
        "symbol": redact(span["qualified_name"] or span["name"])[:160],
        "symbol_start": span["start_line"],
        "symbol_end": span["end_line"],
        "excerpt_start": start,
        "excerpt": redact("\n".join(lines[start - 1:end]))[:640],
        "inferred_calls": [],
    }
    admitted = {file}

    def admit(path):
        if path not in admitted:
            if not allowed(path):
                return False
            index.workspace_fs.stat_regular(path)
            admitted.add(path)
        return True

    for edge in lookup["edges"]:
        other = edge["path"]
        try:
            if not all(admit(path) for path in (edge["source_path"], edge["target_path"])):
                continue
        except (OSError, ValueError, RuntimeError):
            continue
        context["inferred_calls"].append({
            "file": redact(other)[:200],
            "symbol": redact(edge["qualified_name"] or edge["name"])[:160],
            "direction": edge["direction"],
            "depth": edge["depth"],
            "line": edge["start_line"],
        })
        if len(context["inferred_calls"]) >= 4:
            break
    return context


def source_diagnostics(
    stdout: str, stderr: str, root: Path, *, limit: int = 8,
    repository_index=None, path_allowed=None,
) -> list[dict]:
    """Extract navigation hints; enrich only with authorized, current indexed code."""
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
                record = {"file": file, "line": number, "col": col or None, "code": code or None, "message": message}
                if (len(found) < 2 and path_allowed is not None
                        and getattr(repository_index, "root_path", None) == root):
                    try:
                        context = _causal_context(repository_index, file, number, path_allowed)
                    except (OSError, ValueError, RuntimeError, sqlite3.Error):
                        context = None
                    if context:
                        record["causal_context"] = context
                found.append(record)
                if len(found) >= limit:
                    return found
    return found
