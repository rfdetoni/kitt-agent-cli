"""Repository file scanner with git-native discovery and symlink-safe fallbacks."""
from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from pathlib import Path
from typing import Callable, Dict, Iterable, List

from kitt.domain.discovery import is_metadata_path
from kitt.domain.maven import MAVEN_CACHE_DIR
from kitt.security.toolchain_profile import TOOLCHAIN_CACHE_DIR
from kitt.security.workspace_fs import WorkspaceFileStat, WorkspaceFileSystem

MANIFEST_NAMES = {
    "pyproject.toml": "python",
    "setup.py": "python",
    "package.json": "node",
    "pom.xml": "java",
    "build.gradle": "java",
    "build.gradle.kts": "java",
    "settings.gradle": "java",
    "settings.gradle.kts": "java",
    "Cargo.toml": "rust",
    "go.mod": "go",
    "go.work": "go",
}
MANIFEST_SUFFIXES = {".sln": "dotnet", ".csproj": "dotnet", ".fsproj": "dotnet"}
IGNORED_DIRS = {
    ".git", ".venv", "venv", "node_modules", "target", "build",
    "dist", "__pycache__", ".pytest_cache", MAVEN_CACHE_DIR, TOOLCHAIN_CACHE_DIR,
}
IGNORED_EXTS = {
    ".pyc", ".pyo", ".pyd", ".so", ".dll", ".exe", ".bin", ".zip",
    ".tar", ".gz", ".png", ".jpg", ".pdf", ".log",
}
# WorkspaceFileSystem.atomic_write stages payloads as
# ``.<target>.<16-hex>.tmp`` in the destination directory. They are an
# implementation detail, not repository content. Indexing them can also race
# the final rename on Windows where an open reader may block os.replace().
_ATOMIC_WRITE_TEMP_RE = re.compile(r"^\..+\.[0-9a-f]{16}\.tmp$")


class RepositoryScanner:
    """Scan workspace files without following symlinks or special files."""

    def __init__(self, root_dir: str | Path):
        self.root_path = Path(root_dir).resolve()
        self.workspace_fs = WorkspaceFileSystem(self.root_path)
        self._kittignore = self._load_kittignore()
        self._git_inventory: list[str] | None = None
        self._has_git_inventory = False
        self.byte_budget_exhausted = False

    def _load_kittignore(self) -> List[str]:
        try:
            text, _ = self.workspace_fs.read_text(".kittignore", max_bytes=512 * 1024)
        except (FileNotFoundError, PermissionError, ValueError, OSError):
            return []
        patterns = []
        for line in text.splitlines():
            clean = line.strip()
            if clean and not clean.startswith("#"):
                patterns.append(clean.rstrip("/"))
        return patterns

    def _is_ignored(self, rel_path: str) -> bool:
        path = Path(rel_path)
        parts = path.parts
        if is_metadata_path(rel_path) or any(part in IGNORED_DIRS for part in parts):
            return True
        if _ATOMIC_WRITE_TEMP_RE.fullmatch(path.name):
            return True
        return any(
            fnmatch.fnmatch(rel_path, pattern)
            or any(fnmatch.fnmatch(part, pattern) for part in parts)
            for pattern in self._kittignore
        )

    def _git_files(self, timeout: float = 5.0) -> list[str] | None:
        try:
            inside = subprocess.run(
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=str(self.root_path),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
            )
            if inside.returncode != 0 or inside.stdout.strip() != "true":
                return None
            out = subprocess.check_output(
                ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                 "--exclude=.kitt", "--exclude=.kitt-router.json", "--exclude=.kitt-toolchain-cache"],
                cwd=str(self.root_path),
                stderr=subprocess.DEVNULL,
                timeout=timeout,
            )
            result = []
            for raw in out.split(b"\0"):
                if not raw:
                    continue
                candidate = raw.decode("utf-8", errors="surrogateescape")
                try:
                    normalized = self.workspace_fs.relative(candidate)
                except PermissionError:
                    continue
                if normalized != "." and not is_metadata_path(normalized):
                    result.append(normalized)
            return result
        except Exception:
            return None

    def _inventory(self) -> list[str] | None:
        if not self._has_git_inventory:
            self._git_inventory = self._git_files()
            self._has_git_inventory = True
        return self._git_inventory

    @staticmethod
    def _manifest_kind(path: str) -> str | None:
        p = Path(path)
        return MANIFEST_NAMES.get(p.name) or MANIFEST_SUFFIXES.get(p.suffix)

    def _safe_stat_regular(self, rel_path: str) -> WorkspaceFileStat | None:
        """Validate a file through the canonical no-follow workspace boundary."""
        try:
            normalized = self.workspace_fs.relative(rel_path)
            if normalized == ".":
                return None
            return self.workspace_fs.stat_regular(normalized)
        except (FileNotFoundError, IsADirectoryError, OSError, PermissionError):
            return None

    def detect_modules(
        self,
        max_depth: int | None = None,
        max_manifests: int = 2000,
        max_directories: int = 50_000,
        should_stop: Callable[[], bool] | None = None,
    ) -> List[Dict[str, str]]:
        modules: list[Dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        stopping = should_stop or (lambda: False)
        if stopping():
            return []

        git_files = self._inventory()
        if stopping():
            return []
        if git_files is not None:
            candidates: Iterable[str] = sorted(git_files)
            for rel_file in candidates:
                if stopping():
                    break
                if len(modules) >= max_manifests:
                    break
                kind = self._manifest_kind(rel_file)
                if not kind or self._is_ignored(rel_file) or self._safe_stat_regular(rel_file) is None:
                    continue
                if max_depth is not None:
                    depth = len(Path(rel_file).parent.parts)
                    if depth > max(0, int(max_depth)):
                        continue
                rel_dir = Path(rel_file).parent.as_posix()
                root = "." if rel_dir in {"", "."} else rel_dir
                filename = Path(rel_file).name
                manifest_path = f"./{filename}" if root == "." else f"{root}/{filename}"
                key = (root, rel_file)
                if key in seen:
                    continue
                seen.add(key)
                modules.append(
                    {"root_path": root, "kind": kind, "manifest_path": manifest_path}
                )
        else:
            visited = 0
            for path, dirs, files in os.walk(self.root_path, followlinks=False):
                if stopping():
                    break
                visited += 1
                if visited > max_directories or len(modules) >= max_manifests:
                    break
                safe_dirs = []
                for directory in sorted(dirs):
                    if stopping():
                        break
                    candidate = Path(path) / directory
                    try:
                        rel_dir = candidate.relative_to(self.root_path).as_posix()
                    except ValueError:
                        continue
                    if not self._is_ignored(rel_dir) and self.workspace_fs.is_safe_directory(rel_dir):
                        safe_dirs.append(directory)
                dirs[:] = safe_dirs

                rel_obj = Path(path).relative_to(self.root_path)
                rel = rel_obj.as_posix()
                if max_depth is not None and len(rel_obj.parts) >= max(0, int(max_depth)):
                    dirs.clear()
                for filename in sorted(files):
                    if stopping():
                        break
                    kind = self._manifest_kind(filename)
                    if not kind:
                        continue
                    rel_file = f"{rel}/{filename}" if rel != "." else filename
                    if self._is_ignored(rel_file) or self._safe_stat_regular(rel_file) is None:
                        continue
                    root = "." if rel == "." else rel
                    key = (root, rel_file)
                    if key in seen:
                        continue
                    seen.add(key)
                    manifest_path = f"./{filename}" if root == "." else f"{root}/{filename}"
                    modules.append(
                        {
                            "root_path": root,
                            "kind": kind,
                            "manifest_path": manifest_path,
                        }
                    )
                    if len(modules) >= max_manifests:
                        break

        if stopping():
            return []
        modules.sort(key=lambda item: (item["root_path"], item["manifest_path"] or ""))
        if not modules:
            modules.append({"root_path": ".", "kind": "generic", "manifest_path": None})
        return modules

    def scan_relative_files(
        self,
        max_files: int = 20000,
        max_file_bytes: int = 512 * 1024,
        max_total_bytes: int = 256 * 1024 * 1024,
        should_stop: Callable[[], bool] | None = None,
    ) -> List[str]:
        return [entry.rel_path for entry in self.scan_file_stats(
            max_files=max_files, max_file_bytes=max_file_bytes, max_total_bytes=max_total_bytes,
            should_stop=should_stop,
        )]

    def scan_file_stats(
        self,
        max_files: int = 20000,
        max_file_bytes: int = 512 * 1024,
        max_total_bytes: int = 256 * 1024 * 1024,
        should_stop: Callable[[], bool] | None = None,
        known_text: Callable[[WorkspaceFileStat], bool] | None = None,
    ) -> list[WorkspaceFileStat]:
        """Discover safe files once, probing binary prefixes only as needed."""
        total_bytes = 0
        self.byte_budget_exhausted = False
        results: list[WorkspaceFileStat] = []
        stopping = should_stop or (lambda: False)

        def accept(rel_path: str) -> WorkspaceFileStat | None:
            nonlocal total_bytes
            if stopping():
                return None
            path = Path(rel_path)
            if path.suffix in IGNORED_EXTS or self._is_ignored(rel_path):
                return None
            file_stat = self._safe_stat_regular(rel_path)
            if file_stat is None:
                return None
            if file_stat.size > max_file_bytes:
                return None
            if total_bytes + file_stat.size > max_total_bytes:
                self.byte_budget_exhausted = True
                return None
            if known_text is None or not known_text(file_stat):
                try:
                    sample = self.workspace_fs.read_prefix(rel_path, max_bytes=min(4096, max_file_bytes))
                except (OSError, PermissionError, ValueError):
                    return None
                if b"\0" in sample.content:
                    return None
                file_stat = WorkspaceFileStat(rel_path, sample.size, sample.mtime_ns, sample.change_stamp)
                if file_stat.size > max_file_bytes:
                    return None
                if total_bytes + file_stat.size > max_total_bytes:
                    self.byte_budget_exhausted = True
                    return None
            total_bytes += file_stat.size
            return file_stat

        if stopping():
            return []
        git_files = self._inventory()
        if stopping():
            return results
        if git_files is not None:
            for rel in dict.fromkeys(git_files):
                if stopping():
                    break
                if entry := accept(rel):
                    results.append(entry)
                    if len(results) >= max_files:
                        break
            return results

        for root, dirs, filenames in os.walk(self.root_path, followlinks=False):
            if stopping():
                break
            safe_dirs = []
            for directory in sorted(dirs):
                if stopping():
                    break
                candidate = Path(root) / directory
                try:
                    rel_dir = candidate.relative_to(self.root_path).as_posix()
                except ValueError:
                    continue
                if not self._is_ignored(rel_dir) and self.workspace_fs.is_safe_directory(rel_dir):
                    safe_dirs.append(directory)
            dirs[:] = safe_dirs

            for filename in sorted(filenames):
                if stopping():
                    break
                rel = (Path(root) / filename).relative_to(self.root_path).as_posix()
                if entry := accept(rel):
                    results.append(entry)
                    if len(results) >= max_files:
                        return results
        return results

    def scan_files(
        self,
        max_files: int = 20000,
        max_file_bytes: int = 512 * 1024,
        max_total_bytes: int = 256 * 1024 * 1024,
    ) -> List[Path]:
        """Compatibility facade returning lexical Paths after safe discovery."""
        return [
            self.root_path / rel
            for rel in self.scan_relative_files(
                max_files=max_files,
                max_file_bytes=max_file_bytes,
                max_total_bytes=max_total_bytes,
            )
        ]
