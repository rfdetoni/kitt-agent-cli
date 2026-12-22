"""Bounded local memory of *suggestions*, never commands or passing checks."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import time
from pathlib import Path

from kitt.runtime.state import RuntimeStateStore
from kitt.security.workspace_fs import WorkspaceFileSystem


_STATE_SCOPE = "__workspace_rescue_recipes__"
_STATE_KEY = "goal.rescue.recipes.v1"
_TTL = 7 * 86_400
_CAPACITY = 24
_MAX_FILE = 512 * 1024
# Only direct, repository-registered gates. A mutable container tag or a
# remote worker's reported backend alone does not identify its toolchain.
_PROJECTS = {
    "java": (("pom.xml", "mvnw", ".mvn/wrapper/maven-wrapper.properties",
              ".mvn/maven.config", ".mvn/jvm.config", ".mvn/extensions.xml"), ("mvn", "java")),
    "jvm": (("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
             "gradle.lockfile", "gradle.properties", "gradlew",
             "gradle/wrapper/gradle-wrapper.properties"), ("gradle", "java")),
    "rust": (("Cargo.toml", "Cargo.lock", "rust-toolchain", "rust-toolchain.toml",
              ".cargo/config", ".cargo/config.toml"), ("cargo", "rustc")),
    "node": (("package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
              "bun.lock", "bun.lockb", "npm-shrinkwrap.json"), ("node",)),
}
_TRUSTED_PATH = "/usr/local/bin:/usr/bin:/bin"


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def gate_fingerprint(name: str, argv: list[str]) -> str:
    """Exact host gate identity; a name alone can describe different commands."""
    return _digest([name, argv])


def _system_tool(name: str) -> tuple | None:
    """Capture the actual fixed binary revision without launching a process."""
    if os.name != "posix":
        return None
    try:
        actual = shutil.which(name)
        system = shutil.which(name, path=_TRUSTED_PATH)
        if not actual or not system:
            return None
        path = Path(actual).resolve(strict=True)
        if path != Path(system).resolve(strict=True):
            return None
        for ancestor in (path, *path.parents, *Path(actual).parents):
            info = ancestor.stat()
            if info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                return None
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            return None
        # Refuse dynamic launchers and PATH-managed shims rather than
        # pretending that an unchanged launcher proves the actual tool did
        # not change. Known distro scripts (mvn/npm) also bind package state.
        return str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    except (OSError, RuntimeError):
        return None


def recipe_environment(root, name: str, argv: list[str], backend: str) -> str | None:
    """Conservative project/toolchain stamp for a host-observed isolated gate.

    This is not a proof that the working tree or all dependencies are unchanged.
    It qualifies only reuse of a diagnostic hint, never skip/approval/execution.
    """
    family, _, _ = name.partition(".")
    if backend != "bubblewrap" or family not in _PROJECTS or not argv:
        return None
    paths, tools = _PROJECTS[family]
    # Version-manager and project wrappers can select a different cached JDK,
    # tool distribution or downloaded binary without changing a system executable.
    # Decline reuse unless the checked toolchain uses direct, system binaries.
    if "/" in argv[0] or "\\" in argv[0]:
        return None
    identities = [_system_tool(tool) for tool in dict.fromkeys(("bwrap", *tools, argv[0]))]
    if any(identity is None for identity in identities):
        return None
    files = []
    try:
        fs = WorkspaceFileSystem(root, max_file_bytes=_MAX_FILE)
        for rel in paths:
            try:
                files.append((rel, fs.read(rel).sha256))
            except FileNotFoundError:
                files.append((rel, None))
        if not any(fingerprint is not None for _, fingerprint in files):
            return None
        # These are hints scoped to this checkout and bounded inputs. Do not
        # persist paths, the manifest contents, raw errors, or parameter values.
        return _digest([str(fs.root), backend, identities, files])
    except (OSError, ValueError):
        return None


def recipe_key(diagnostic: str, gate: str, environment: str) -> str:
    return _digest([diagnostic, gate, environment])


class RescueRecipes:
    def __init__(self, runtime):
        db = getattr(runtime, "database", None)
        workspace = getattr(runtime, "workspace_id", "")
        self.state = RuntimeStateStore(db, workspace, _STATE_SCOPE) if db is not None and workspace else None

    @staticmethod
    def _recent(previous, now):
        if not isinstance(previous, dict):
            return {}
        return {
            key: row for key, row in previous.items()
            if isinstance(row, dict) and isinstance(row.get("hypothesis"), str)
            and type(row.get("verified_at")) in (int, float)
            and 0 <= now - row["verified_at"] < _TTL
        }

    def get(self, key: str) -> str | None:
        if self.state is None:
            return None
        try:
            row = self._recent(self.state.get(_STATE_KEY), time.time()).get(key)
            return row["hypothesis"] if row else None
        except (OSError, ValueError, sqlite3.Error):
            return None

    def change(self, key: str, hypothesis: str, *, verified: bool) -> None:
        if self.state is None:
            return
        try:
            for _ in range(2):
                now = time.time()
                previous = self.state.get(_STATE_KEY)
                rows = self._recent(previous, now)
                if verified:
                    rows[key] = {"hypothesis": hypothesis, "verified_at": now}
                elif rows.get(key, {}).get("hypothesis") == hypothesis:
                    del rows[key]
                else:
                    return
                recent = sorted(rows.items(), key=lambda pair: pair[1]["verified_at"], reverse=True)
                if self.state.set(_STATE_KEY, dict(recent[:_CAPACITY]), ttl_seconds=_TTL, expected_value=previous):
                    return
        except (OSError, ValueError, sqlite3.Error):
            # A hint can be forgotten; verification is independent of storage.
            return
