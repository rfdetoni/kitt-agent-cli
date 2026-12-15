"""Complete, bounded filesystem fallback for SafeRuntime repository search."""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from kitt.index.scanner import RepositoryScanner
from kitt.security.workspace_fs import WorkspaceFileSystem
from kitt.security.workspace_mutations import list_entries


def full_scan_search(
    root: str | Path,
    args: dict[str, Any],
    *,
    path_allowed=None,
    directory_allowed=None,
    _isolated: bool = False,
) -> dict[str, Any]:
    pattern = str(args.get("query", args.get("pattern", "")) or "")
    if not pattern or len(pattern) > 500:
        raise ValueError("Invalid search pattern")
    regex_mode = bool(args.get("regex", False))
    scoped = "path" in args
    if scoped and regex_mode:
        raise ValueError("scoped search supports literal patterns only")
    if regex_mode and not _isolated:
        import json
        import os
        import subprocess
        import sys
        root_path = Path(root).resolve()
        paths = RepositoryScanner(root_path).scan_relative_files()
        if path_allowed is not None:
            paths = [path for path in paths if path_allowed(path)]
        environment = dict(os.environ)
        environment["PYTHONPATH"] = os.pathsep.join(str(path) for path in sys.path if path)
        try:
            result = subprocess.run(
                [sys.executable, "-m", "kitt.runtime.regex_worker"],
                input=json.dumps({"root": str(root_path), "args": args, "paths": paths}),
                capture_output=True, text=True, encoding="utf-8", env=environment, timeout=3.0,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("Regex search exceeded its 3 second execution deadline") from exc
        if result.returncode != 0:
            raise ValueError("Isolated regex search failed")
        response = json.loads(result.stdout)
        if "error" in response:
            raise ValueError(response["error"])
        return response
    case_sensitive = bool(args.get("case_sensitive", False))
    try:
        expression = re.compile(
            pattern if regex_mode else re.escape(pattern),
            0 if case_sensitive else re.IGNORECASE,
        )
    except re.error as exc:
        raise ValueError(f"Invalid regex: {exc}") from exc

    def bounded_int(value, default: int, minimum: int, maximum: int) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = default
        return max(minimum, min(parsed, maximum))

    max_results = bounded_int(args.get("max_results", args.get("limit", 80)), 80, 1, 500)
    max_per_file = bounded_int(args.get("max_per_file", 8), 8, 1, 100)
    max_tokens = bounded_int(args.get("max_tokens", args.get("token_budget", 1200)), 1200, 64, 8000)
    byte_budget = max_tokens * 4
    root_path = Path(root).resolve()
    allowed = path_allowed or (lambda _path: True)

    hits: list[dict[str, Any]] = []
    per_file: dict[str, int] = {}
    matched_files: set[str] = set()
    total_seen = 0
    bytes_used = 0
    budget_exhausted = False
    result_limit_hit = False
    scan_incomplete = False
    deadline = time.monotonic() + 2.0
    fs = WorkspaceFileSystem(root_path)
    if scoped:
        relative_root = fs.relative(str(args["path"]))
        collection = list_entries(
            fs, relative_root, limit=20_000,
            depth=bounded_int(args.get("depth", 32), 32, 1, 32) if args.get("recursive", False) else 1,
            entry_type="file", path_allowed=allowed,
            directory_allowed=directory_allowed or allowed,
        )
        paths = [root_path / entry["path"] for entry in collection["entries"]]
        scan_incomplete = collection["truncated"]
    else:
        paths = RepositoryScanner(root_path).scan_files()
    total_bytes = 0

    for path in paths:
        if scoped and time.monotonic() >= deadline:
            scan_incomplete = True
            break
        try:
            relative = path.relative_to(root_path).as_posix()
        except ValueError:
            continue
        if not allowed(relative):
            continue
        try:
            if path.is_symlink() or not path.is_file():
                continue
            import io
            if scoped:
                file_stat = fs.stat_regular(relative)
                if file_stat.size > 512 * 1024 or total_bytes + file_stat.size > 256 * 1024 * 1024:
                    scan_incomplete = True
                    continue
                content = fs.read(relative, max_bytes=512 * 1024).content
                total_bytes += len(content)
                if b"\x00" in content:
                    scan_incomplete = True
                    continue
                text = content.decode("utf-8")
            else:
                text, _ = fs.read_text(relative)
            with io.StringIO(text) as handle:
                for line_number, line in enumerate(handle, 1):
                    if scoped and time.monotonic() >= deadline:
                        scan_incomplete = True
                        break
                    match = expression.search(line)
                    if match is None:
                        continue
                    total_seen += 1
                    matched_files.add(relative)
                    used = per_file.get(relative, 0)
                    if used >= max_per_file:
                        continue
                    if len(hits) >= max_results:
                        result_limit_hit = True
                        break
                    rendered = line.rstrip("\r\n")
                    if len(rendered) > 300:
                        start = max(0, match.start() - 120)
                        end = min(len(rendered), match.end() + 160)
                        rendered = ("…" if start else "") + rendered[start:end] + ("…" if end < len(line.rstrip()) else "")
                    text_truncated = False
                    if scoped:
                        available = byte_budget - bytes_used - len(relative.encode("utf-8")) - 48
                        if available <= 0:
                            budget_exhausted = True
                            break
                        payload = rendered.encode("utf-8")
                        text_truncated = len(payload) > available
                        if text_truncated:
                            suffix = "…" if available >= 3 else ""
                            rendered = payload[:available - len(suffix.encode())].decode("utf-8", errors="ignore") + suffix
                    hit = {
                        "path": relative,
                        "line": line_number,
                        "column": match.start() + 1,
                        "text": rendered,
                        "before": [],
                        "after": [],
                        "score": 0.0,
                    }
                    if scoped and text_truncated:
                        hit["text_truncated"] = True
                    cost = len(relative.encode("utf-8")) + len(rendered.encode("utf-8")) + 48
                    if hits and bytes_used + cost > byte_budget:
                        budget_exhausted = True
                        break
                    hits.append(hit)
                    per_file[relative] = used + 1
                    bytes_used += cost
                if budget_exhausted or result_limit_hit:
                    break
        except (OSError, UnicodeError, ValueError):
            if scoped:
                scan_incomplete = True
            continue

    omitted = max(0, total_seen - len(hits))
    if budget_exhausted or result_limit_hit or scan_incomplete:
        omitted = max(1, omitted)
    return {
        "hits": hits,
        "matched_files": len(matched_files),
        "total_matches_seen": total_seen,
        "omitted_matches": omitted,
        "estimated_tokens": (bytes_used + 3) // 4,
        "backend": "scanner",
        "complete_file_scan": not scan_incomplete and (not scoped or not (budget_exhausted or result_limit_hit)),
        "budget_exhausted": budget_exhausted,
        "result_limit_hit": result_limit_hit,
    }
