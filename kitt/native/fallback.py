from __future__ import annotations

import ast
import hashlib
import os
import re
import stat
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

_TEXT_EXTENSIONS = {
    ".py", ".java", ".kt", ".kts", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".go", ".rs", ".c", ".h", ".cpp", ".hpp", ".cs", ".rb", ".php", ".swift",
    ".toml", ".yaml", ".yml", ".json", ".xml", ".md", ".txt", ".properties",
}
_IGNORED_DIRS = {".git", ".kitt", "node_modules", "target", "build", "dist", ".venv", "venv", "__pycache__"}


def _sha(text: str | bytes) -> str:
    data = text if isinstance(text, bytes) else text.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _estimate_tokens(text: str) -> int:
    return (len(text) + 3) // 4


def _iter_files(root: Path) -> Iterable[Path]:
    from kitt.index.scanner import RepositoryScanner
    yield from RepositoryScanner(root).scan_files(max_files=100000, max_file_bytes=4 * 1024 * 1024)


def _compact_line(line: str, match_start: int, match_len: int) -> str:
    if len(line) <= 360:
        return line
    left = max(0, match_start - 140)
    right = min(len(line), match_start + max(1, match_len) + 140)
    return ("…" if left else "") + line[left:right] + ("…" if right < len(line) else "")


def search(root: Path, query: str, *, regex: bool = False, case_sensitive: bool = False,
           max_results: int = 50, max_per_file: int = 8, context_lines: int = 1,
           token_budget: int = 1200) -> dict[str, Any]:
    if regex:
        from kitt.runtime.search_fallback import full_scan_search
        return full_scan_search(root, {"query": query, "regex": True, "case_sensitive": case_sensitive,
                                      "max_results": max_results, "max_per_file": max_per_file,
                                      "token_budget": token_budget})
    flags = 0 if case_sensitive else re.IGNORECASE
    pattern = re.compile(query if regex else re.escape(query), flags)
    hits: list[dict[str, Any]] = []
    per_file: dict[str, int] = defaultdict(int)
    total = 0
    used_tokens = 0
    matched_files: set[str] = set()
    for path in _iter_files(root):
        try:
            from kitt.security.workspace_fs import WorkspaceFileSystem
            text, _ = WorkspaceFileSystem(root).read_text(path.relative_to(root), max_bytes=4 * 1024 * 1024)
        except (OSError, PermissionError, ValueError):
            continue
        rel = path.relative_to(root).as_posix()
        lines = text.splitlines()
        for index, line in enumerate(lines):
            match = pattern.search(line)
            if not match:
                continue
            total += 1
            if per_file[rel] >= max_per_file or len(hits) >= max_results:
                continue
            start = max(0, index - context_lines)
            end = min(len(lines), index + context_lines + 1)
            rendered = _compact_line(line, match.start(), match.end() - match.start())
            before, after = lines[start:index], lines[index + 1:end]
            cost = _estimate_tokens(rendered + "\n".join(before + after)) + 12
            if hits and used_tokens + cost > token_budget:
                continue
            used_tokens += cost
            per_file[rel] += 1
            matched_files.add(rel)
            hits.append({
                "path": rel, "line": index + 1, "column": match.start() + 1,
                "text": rendered, "before": before, "after": after,
                "score": 1.0 / (1.0 + index / 10000.0),
            })
    return {
        "hits": hits, "matched_files": len(matched_files), "total_matches_seen": total,
        "omitted_matches": max(0, total - len(hits)), "estimated_tokens": used_tokens,
    }


def _python_symbols(rel: str, text: str) -> list[dict[str, Any]]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    data = text.encode("utf-8")
    # Python physical lines do not split on Unicode control/line separators
    # inside strings/comments. AST columns and symbol hashes are byte based.
    offsets = [0, *(match.end() for match in re.finditer(rb"\r\n|\r|\n", data)), len(data)]
    out: list[dict[str, Any]] = []
    stack: list[str] = []

    class Visitor(ast.NodeVisitor):
        def _record(self, node: ast.AST, name: str, kind: str) -> None:
            start_line = int(getattr(node, "lineno", 1))
            end_line = int(getattr(node, "end_lineno", start_line))
            start_byte = offsets[start_line - 1]
            end_byte = offsets[end_line]
            raw = data[start_byte:end_byte]
            qname = "::".join([*stack, name]) if stack else name
            out.append({
                "id": f"{rel}::{qname}", "path": rel, "name": name,
                "qualified_name": qname, "kind": kind, "start_line": start_line,
                "end_line": end_line, "start_byte": start_byte, "end_byte": end_byte,
                "source_hash": _sha(raw),
            })

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self._record(node, node.name, "class")
            stack.append(node.name); self.generic_visit(node); stack.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._record(node, node.name, "function")
            stack.append(node.name); self.generic_visit(node); stack.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.visit_FunctionDef(node)  # type: ignore[arg-type]

    Visitor().visit(tree)
    return out


_GENERIC_DEFS = re.compile(
    r"^\s*(?:(?:public|private|protected|static|final|abstract|async|export|pub|internal|open)\s+)*"
    r"(?:(class|interface|enum|record|struct|trait|fn|func|function|def|type)\s+)?"
    r"([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:\([^;{}]*\))?\s*(?:\{|:)", re.MULTILINE
)


def _generic_symbols(rel: str, text: str) -> list[dict[str, Any]]:
    out = []
    encoded = text.encode("utf-8")
    for match in _GENERIC_DEFS.finditer(text):
        name = match.group(2)
        if name in {"if", "for", "while", "switch", "catch", "else", "try", "do", "new", "return"}:
            continue
        start_line = text.count("\n", 0, match.start()) + 1
        line_end = text.find("\n", match.end())
        if line_end < 0:
            line_end = len(text)
        # Fallback deliberately uses a single-line range; native Tree-sitter is authoritative.
        start_byte = len(text[:match.start()].encode("utf-8"))
        end_byte = len(text[:line_end].encode("utf-8"))
        kind = match.group(1) or "callable"
        out.append({
            "id": f"{rel}::{name}", "path": rel, "name": name,
            "qualified_name": name, "kind": kind, "start_line": start_line,
            "end_line": start_line, "start_byte": start_byte, "end_byte": end_byte,
            "source_hash": _sha(encoded[start_byte:end_byte]),
        })
    return out


def symbols_in_file(root: Path, rel: str) -> list[dict[str, Any]]:
    path = (root / rel).resolve()
    if root not in path.parents and path != root:
        raise PermissionError("path escapes repository root")
    # Preserve physical newlines so AST-derived UTF-8 byte offsets stay aligned
    # with the raw bytes later sliced by read_symbol/replace_symbol on Windows.
    from kitt.security.workspace_fs import WorkspaceFileSystem
    text = WorkspaceFileSystem(root).read(rel).content.decode("utf-8", errors="replace")
    return _python_symbols(rel, text) if path.suffix.lower() == ".py" else _generic_symbols(rel, text)


def find_symbols(root: Path, query: str, limit: int = 50) -> list[dict[str, Any]]:
    q = query.casefold()
    out = []
    for path in _iter_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            syms = symbols_in_file(root, rel)
        except (OSError, SyntaxError):
            continue
        out.extend(s for s in syms if q in s["name"].casefold() or q in s["qualified_name"].casefold() or q in s["id"].casefold())
        if len(out) >= limit * 4:
            break
    out.sort(key=lambda s: (not (s["name"].casefold() == q or s["qualified_name"].casefold() == q), len(s["qualified_name"]), s["path"]))
    return out[:max(1, min(limit, 500))]


def read_symbol(root: Path, symbol_id: str) -> dict[str, Any] | None:
    from kitt.security.workspace_fs import WorkspaceFileSystem

    rel = symbol_id.split("::", 1)[0]
    try:
        raw = WorkspaceFileSystem(root).read(rel).content
    except FileNotFoundError:
        return None
    text = raw.decode("utf-8", "strict")
    symbols = _python_symbols(rel, text) if Path(rel).suffix.lower() == ".py" else _generic_symbols(rel, text)
    matches = [symbol for symbol in symbols if symbol["id"] == symbol_id]
    if len(matches) != 1:
        return None
    symbol = matches[0]
    return {
        "symbol": symbol,
        "source": raw[symbol["start_byte"]:symbol["end_byte"]].decode("utf-8", "strict"),
    }


def references(root: Path, symbol_id: str, limit: int = 100) -> list[dict[str, Any]]:
    target = symbol_id.rsplit("::", 1)[-1]
    pattern = re.compile(rf"\b{re.escape(target)}\b")
    out = []
    for path in _iter_files(root):
        try:
            from kitt.security.workspace_fs import WorkspaceFileSystem
            text, _ = WorkspaceFileSystem(root).read_text(path.relative_to(root), max_bytes=4 * 1024 * 1024)
        except (OSError, PermissionError, ValueError):
            continue
        rel = path.relative_to(root).as_posix()
        syms = symbols_in_file(root, rel)
        for index, line in enumerate(text.splitlines(), 1):
            if not pattern.search(line):
                continue
            if any(s["name"] == target and s["start_line"] == index for s in syms):
                continue
            containers = [s for s in syms if s["start_line"] <= index <= s["end_line"]]
            containers.sort(key=lambda s: s["end_line"] - s["start_line"])
            out.append({
                "path": rel, "line": index,
                "containing_symbol": containers[0]["id"] if containers else None,
                "target_name": target, "kind": "fallback_reference",
            })
            if len(out) >= limit:
                return out
    return out


def replace_symbol(root: Path, symbol_id: str, replacement: str, expected_hash: str | None = None,
                   validate_syntax: bool = True) -> dict[str, Any]:
    current = read_symbol(root, symbol_id)
    if not current:
        raise KeyError(f"symbol not found: {symbol_id}")
    sym = current["symbol"]
    path = root / sym["path"]
    # The compatibility parser is structural only for Python.  For other
    # languages its ranges are intentionally approximate, so editing through
    # them could truncate a declaration/body. Fail closed and let apply_patch
    # handle those platforms when the Rust/Tree-sitter engine is unavailable.
    if path.suffix.lower() != ".py":
        raise RuntimeError(
            "structural editing for this language requires the KITT native engine; use apply_patch fallback"
        )
    if expected_hash and expected_hash != sym["source_hash"]:
        raise RuntimeError("optimistic edit conflict: symbol hash changed")
    raw = path.read_bytes()
    replacement_bytes = replacement.encode("utf-8")
    updated = raw[:sym["start_byte"]] + replacement_bytes + raw[sym["end_byte"]:]
    if raw == updated:
        return {
            "path": sym["path"], "old_hash": sym["source_hash"],
            "new_hash": sym["source_hash"], "changed": False,
        }
    if validate_syntax:
        ast.parse(updated.decode("utf-8", "strict"))
    original_mode = stat.S_IMODE(path.stat().st_mode)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(updated)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp_path = Path(tmp.name)
        os.chmod(tmp_path, original_mode)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return {
        "path": sym["path"], "old_hash": sym["source_hash"],
        "new_hash": _sha(replacement_bytes), "changed": True,
    }


def replace_block(
    root: Path,
    path: str,
    search: str,
    replacement: str,
    expected_file_hash: str | None = None,
    validate_syntax: bool = True,
) -> dict[str, Any]:
    if not search:
        raise ValueError("search block must not be empty")

    target = (root / path).resolve()
    try:
        relative = target.relative_to(root).as_posix()
    except ValueError as exc:
        raise PermissionError("path escapes repository root") from exc
    if target.is_symlink() or not target.is_file():
        raise PermissionError("block replacement requires a regular workspace file")

    raw = target.read_bytes()
    old_file_hash = _sha(raw)
    if expected_file_hash is not None and expected_file_hash != old_file_hash:
        raise RuntimeError("optimistic edit conflict: file hash changed")

    text = raw.decode("utf-8", "strict")

    # SEARCH/REPLACE blocks are generated with LF newlines, while Git worktrees
    # on Windows may materialize files as CRLF. Match semantically equivalent
    # line endings without normalizing the entire file or changing its EOL style.
    normalized_search = search.replace("\r\n", "\n").replace("\r", "\n")
    normalized_replacement = replacement.replace("\r\n", "\n").replace("\r", "\n")
    newline = "\r\n" if "\r\n" in text else "\n"
    search_text = normalized_search.replace("\n", newline)
    replacement_text = normalized_replacement.replace("\n", newline)

    matches = text.count(search_text)
    if matches == 0:
        raise ValueError("search block was not found")
    if matches > 1:
        raise ValueError(
            f"search block is ambiguous: matched {matches} locations; provide more context"
        )
    if search_text == replacement_text:
        return {
            "path": relative,
            "old_file_hash": old_file_hash,
            "new_file_hash": old_file_hash,
            "replacements": 0,
            "changed": False,
        }

    updated_text = text.replace(search_text, replacement_text, 1)
    updated = updated_text.encode("utf-8")
    if validate_syntax and target.suffix.lower() == ".py":
        ast.parse(updated_text)

    original_mode = stat.S_IMODE(target.stat().st_mode)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            tmp.write(updated)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp_path = Path(tmp.name)
        os.chmod(tmp_path, original_mode)
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    return {
        "path": relative,
        "old_file_hash": old_file_hash,
        "new_file_hash": _sha(updated),
        "replacements": 1,
        "changed": True,
    }


def dependency_edges(root: Path, max_symbols: int = 10000) -> dict[str, list[str]]:
    all_symbols = find_symbols(root, "", max_symbols)
    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sym in all_symbols:
        by_name[sym["name"]].append(sym)
    callish = re.compile(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:\(|\.)")
    result: dict[str, list[str]] = {}
    for sym in all_symbols:
        current = read_symbol(root, sym["id"])
        if not current:
            continue
        deps: list[str] = []
        for name in set(callish.findall(current["source"])):
            if name == sym["name"]:
                continue
            candidates = by_name.get(name, [])
            if len(candidates) == 1:
                deps.append(candidates[0]["id"])
        if deps:
            result[sym["id"]] = sorted(set(deps))
    return result


_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")


def _clean_terminal_lines(raw: str) -> list[str]:
    stripped = _ANSI_ESCAPE_RE.sub("", raw)
    out: list[str] = []
    prev: str | None = None
    repeat = 0
    for raw_line in stripped.splitlines():
        line = raw_line.rsplit("\r", 1)[-1]
        if line == prev and line.strip():
            repeat += 1
            continue
        if repeat >= 2 and out:
            out[-1] = f"{out[-1]} (×{repeat + 1})"
        elif repeat == 1 and prev is not None:
            out.append(prev)
        out.append(line)
        prev = line
        repeat = 0
    if repeat >= 2 and out:
        out[-1] = f"{out[-1]} (×{repeat + 1})"
    elif repeat == 1 and prev is not None:
        out.append(prev)
    return out


def compress_output(
    argv: list[str],
    stdout: str,
    stderr: str,
    returncode: int,
    token_budget: int = 1200,
) -> dict[str, Any]:
    raw = stdout if not stderr else stderr if not stdout else stdout + "\n" + stderr
    cmd = Path(argv[0]).name.casefold() if argv else ""
    for suffix in (".exe", ".cmd", ".bat"):
        if cmd.endswith(suffix):
            cmd = cmd[:-len(suffix)]
            break
    if cmd in {"python", "python3", "py"} and len(argv) >= 3 and argv[1] == "-m":
        cmd = str(argv[2]).casefold()
    family = (
        "search" if cmd in {"grep", "rg", "ripgrep"} else
        "vcs" if cmd in {"git", "gh", "glab"} else
        "build_test" if cmd in {"mvn", "mvnw", "gradle", "gradlew", "cargo", "go", "pytest", "npm", "pnpm", "yarn", "bun", "npx", "jest", "vitest", "playwright", "rspec", "phpunit", "composer", "dotnet", "make", "cmake", "ninja", "sbt"} else
        "diagnostics" if cmd in {"ruff", "mypy", "eslint", "biome", "prettier", "tsc", "shellcheck", "hadolint", "golangci-lint", "checkstyle", "spotbugs", "pmd"} else
        "infra" if cmd in {"docker", "podman", "kubectl", "oc", "terraform", "terragrunt", "pulumi", "helm", "aws", "gcloud", "az"} else
        "listing" if cmd in {"ls", "find", "tree", "wc", "cat", "head", "tail"} else "generic"
    )
    lines = _clean_terminal_lines(raw)
    cleaned_text = "\n".join(lines)
    candidate = cleaned_text
    omitted = max(0, len(raw.splitlines()) - len(lines))
    max_chars = max(256, int(token_budget or 1200) * 4)
    if family == "search":
        groups: dict[str, list[str]] = defaultdict(list)
        search_re = re.compile(r"^(.*?):(\d+)(?::\d+)?:?(.*)$")
        for line in lines:
            m = search_re.match(line)
            if not m:
                continue
            if len(groups[m.group(1)]) < 8:
                groups[m.group(1)].append(f"{m.group(2)}:{m.group(3).strip()}")
            else:
                omitted += 1
        if groups:
            candidate = "\n".join(f"{path}\n" + "\n".join("  " + x for x in rows) for path, rows in sorted(groups.items())[:40])
    elif family == "vcs" and len(lines) > 60:
        vcs_keep = {
            i for i, line in enumerate(lines)
            if line.startswith(("diff --git ", "+++ ", "--- ", "@@ ", "commit ", "Author:", "Date:", "## ", "M ", "A ", "D ", "R ", "?? "))
        }
        vcs_keep.update(range(min(20, len(lines))))
        vcs_keep.update(range(max(0, len(lines) - 20), len(lines)))
        indices = sorted(vcs_keep)[:60]
        candidate = "\n".join(lines[i] for i in indices)
        omitted = max(omitted, len(lines) - len(indices))
    elif family in {"build_test", "diagnostics", "infra"} and len(lines) > 30:
        markers = ("error", "failed", "failure", "exception", "assert", "tests run", "test result", "build success", "build failure", "warning", "caused by", "traceback")
        keep: set[int] = set()
        for i, line in enumerate(lines):
            if any(marker in line.casefold() for marker in markers):
                keep.update(range(max(0, i - 1), min(len(lines), i + 2)))
        if not keep:
            keep.update(range(max(0, len(lines) - 40), len(lines)))
        indices = sorted(keep)[:140]
        candidate = "\n".join(lines[i] for i in indices)
        omitted = max(omitted, len(lines) - len(indices))
    elif len(lines) > 80 and len(cleaned_text) > max_chars:
        head_budget = int(max_chars * 0.55)
        tail_budget = int(max_chars * 0.35)
        head_lines: list[str] = []
        used = 0
        for line in lines:
            cost = len(line) + 1
            if head_lines and used + cost > head_budget:
                break
            head_lines.append(line)
            used += cost
        tail_lines: list[str] = []
        used = 0
        for line in reversed(lines[len(head_lines):]):
            cost = len(line) + 1
            if tail_lines and used + cost > tail_budget:
                break
            tail_lines.append(line)
            used += cost
        tail_lines.reverse()
        dropped = max(0, len(lines) - len(head_lines) - len(tail_lines))
        if dropped > 0:
            candidate = "\n".join(
                head_lines
                + [f"… {dropped} lines omitted (use targeted 'sed -n A,Bp <file>' to read omitted lines) …"]
                + tail_lines
            )
            omitted = max(omitted, dropped)
    if omitted:
        candidate += f"\n… {omitted} routine lines omitted; raw output retained by KITT"
    if len(candidate) > max_chars:
        marker = "\n… [truncated to token budget; raw output retained by KITT] …\n"
        budget = max(64, max_chars - len(marker))
        head = int(budget * 0.60)
        tail = budget - head
        candidate = candidate[:head] + marker + (candidate[-tail:] if tail > 0 else "")
    if not candidate.strip():
        candidate, omitted = raw[:max_chars], 0
    elif len(candidate) > len(raw) and candidate == cleaned_text:
        candidate, omitted = raw, 0
    return {
        "output": candidate, "family": family, "changed": candidate != raw,
        "raw_bytes": len(raw.encode()), "output_bytes": len(candidate.encode()),
        "omitted_lines": omitted, "raw_sha256": _sha(raw),
    }
