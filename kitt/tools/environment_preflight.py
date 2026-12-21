"""Bounded, read-only workspace observations for the execution harness."""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout, wait
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sqlite3
import threading
import time
from typing import Any

from kitt.domain.maven import MAVEN_CACHE_DIR
from kitt.domain.tokens import TokenCounter
from kitt.security.workspace_fs import WorkspaceFileSystem

_STATE_KEY = "workspace.environment_snapshot.v1"
_STATE_SCOPE = "__workspace_environment__"
_TTL_SECONDS = 300
_VERSION_TIMEOUT = 0.8
_FOREGROUND_BUDGET = 2.6
_MAX_MANIFEST_BYTES = 512 * 1024
_SYSTEM_PATH = os.pathsep.join(("/usr/local/bin", "/usr/bin", "/bin"))
_VERSION = re.compile(r"(?<![\d.])\d{1,4}(?:\.\d{1,8}){1,3}(?![\d.])")
_PROJECTS = {
    "maven": (("pom.xml", ".mvn/wrapper/maven-wrapper.properties", "mvnw", "mvnw.cmd"), ("java", "mvn")),
    "gradle": (("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
                "gradle.lockfile", "gradle/wrapper/gradle-wrapper.properties", "gradlew"), ("java", "gradle")),
    "node": (("package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock",
              "npm-shrinkwrap.json"), ("node", "npm")),
    "python": (("pyproject.toml", "requirements.txt", "uv.lock", "Pipfile.lock",
                "poetry.lock", ".python-version"), ("python3",)),
    "rust": (("Cargo.toml", "Cargo.lock", "rust-toolchain.toml", "rust-toolchain"), ("cargo",)),
}
_DB_HINTS = (
    "compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml",
    "application.properties", "src/main/resources/application.properties",
    "src/main/resources/application.yml", "src/main/resources/application.yaml",
)
# All subprocesses are fixed distribution binaries and run outside the project.
# No wrapper, project initialization, Maven settings, or ambient environment.
_PROBE_FLAGS = {"java": "-version"}
_PROCESS_ENV = {
    "PATH": _SYSTEM_PATH, "HOME": os.devnull, "XDG_CONFIG_HOME": os.devnull,
    "LC_ALL": "C", "MAVEN_SKIP_RC": "true", "GRADLE_USER_HOME": os.devnull,
    "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0",
}
_CACHE: OrderedDict[str, dict] = OrderedDict()
_LOCK = threading.Lock()
_STATE_THREADS = ThreadPoolExecutor(max_workers=2)
_STATE_SLOTS = threading.BoundedSemaphore(2)
_WORKSPACE_LOCKS = tuple(threading.Lock() for _ in range(32))


def workspace_preflight_state(database, workspace_id: str, *, enabled: bool):
    if not enabled or database is None or not workspace_id:
        return None
    from kitt.runtime.state import RuntimeStateStore

    return RuntimeStateStore(database, workspace_id, _STATE_SCOPE)


@dataclass(frozen=True)
class EnvironmentSnapshot:
    facts: dict[str, str]
    duration_ms: float
    cache_hit: bool
    probes: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {"facts": dict(self.facts), "cache_hit": self.cache_hit, "duration_ms": self.duration_ms}

    def context_segment(self) -> str:
        if not self.facts:
            return ""
        # Bound the first live message without shortening the frozen prefix.
        payload: dict[str, str] = {}
        for key in sorted(self.facts):
            candidate = {**payload, key: self.facts[key]}
            wire = json.dumps(candidate, sort_keys=True, separators=(",", ":"))
            if TokenCounter.count_tokens("[CTX:ENV]\n" + wire) <= 300:
                payload = candidate
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _system_binary(name: str, root: Path) -> str | None:
    if os.name != "posix":
        return None
    original = shutil.which(name, path=_SYSTEM_PATH)
    if not original:
        return None
    try:
        path = Path(original).resolve(strict=True)
        if path.is_relative_to(root):
            return None
        # A workspace or user-owned PATH shim cannot become trusted by symlink.
        if not path.is_file() or not os.access(path, os.X_OK):
            return None
        for checkpoint in (path, *path.parents, *Path(original).parents):
            info = checkpoint.stat()
            if info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                return None
        return str(path)
    except (OSError, RuntimeError):
        return None


def _version(name: str, root: Path) -> str:
    import subprocess

    executable = _system_binary(name, root)
    if executable is None:
        return "unavailable"
    try:
        output = subprocess.run(
            [executable, _PROBE_FLAGS.get(name, "--version")], cwd="/",
            env=_PROCESS_ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, timeout=_VERSION_TIMEOUT, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unavailable"
    match = _VERSION.search(output.stdout[:4096].decode("utf-8", "replace"))
    return match[0] if match and output.returncode == 0 else "unavailable"


def _git_state(root: Path, process_runner: Any) -> str:
    try:
        if not stat.S_ISDIR((root / ".git").lstat().st_mode):
            return "not_probed"
    except OSError:
        return "not_a_repository"
    executable = _system_binary("git", root)
    if process_runner is None or not executable:
        return "not_probed"
    try:
        result = process_runner.run(
            [executable, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
             "--git-dir=.git", "--work-tree=.", "diff", "--cached", "--quiet",
             "--no-ext-diff", "--no-textconv", "--no-renames", "--ignore-submodules=all", "--"],
            env={"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1",
                 "GIT_ALLOW_PROTOCOL": "", "GIT_INDEX_FILE": ".git/index",
                 "GIT_COMMON_DIR": ".git"},
            timeout_seconds=1, sandbox_profile="workspace-write", require_strong_sandbox=True,
            preinstalled_toolchain_only=True,
        )
        # Never refresh the working tree: Git status can run repo-configured
        # clean filters on racy entries. Diffs over the index do not run them.
        if result.returncode in (0, 1) and not (result.timed_out or result.cancelled):
            return "staged_changes" if result.returncode == 1 else "no_staged_changes"
    except (OSError, RuntimeError, ValueError):
        pass
    return "unavailable"


def _maven_cache(fs: WorkspaceFileSystem) -> str:
    repo = f"{MAVEN_CACHE_DIR}/repository"
    # A populated repository is not proof that this POM builds offline.
    if not fs.is_safe_directory(repo):
        return "empty_or_inaccessible"
    try:
        scan = fs.scan_directory(repo, limit=2)
        return "present_unverified" if scan["entries"] or scan["truncated"] else "empty"
    except (OSError, TypeError, ValueError):
        return "present_unverified"


def _database_hint(data) -> dict[str, str]:
    if any(
        re.search(rb"(?i)jdbc:postgresql:|image:\s*(?:[-\w.]+/)*postgres(?=[:\s]|$)", item.content)
        for item in data.values()
    ):
        return {"postgresql": "configuration_detected; reachability_not_probed"}
    return {}


def _state_call(fn, *args, **kwargs):
    """Existing SQLite storage must not extend the foreground probe deadline."""
    if not _STATE_SLOTS.acquire(blocking=False):
        return None
    try:
        future = _STATE_THREADS.submit(fn, *args, **kwargs)
    except RuntimeError:
        _STATE_SLOTS.release()
        return None
    future.add_done_callback(lambda _: _STATE_SLOTS.release())
    try:
        return future.result(timeout=0.12)
    except (FutureTimeout, OSError, RuntimeError, ValueError, sqlite3.Error):
        return None


def _persist_snapshot(state, groups: dict, observed: float, ttl: float) -> None:
    # The in-memory copy can omit families that disappeared from the workspace,
    # so it cannot act as a SQLite CAS operand. Compare against the actual row
    # and never overwrite a snapshot committed by a later observation.
    durable = state.get(_STATE_KEY)
    if isinstance(durable, dict) and any(
        isinstance(group, dict) and isinstance(group.get("observed"), (int, float))
        and group["observed"] > observed
        for group in durable.values()
    ):
        return
    state.set(_STATE_KEY, groups, ttl_seconds=max(ttl, 1) * 2, expected_value=durable)


class EnvironmentPreflight:
    def __init__(
        self, workspace_root: str | Path, *, state=None, process_runner=None,
        ttl_seconds: float = _TTL_SECONDS,
    ):
        self.fs = WorkspaceFileSystem(workspace_root, max_file_bytes=_MAX_MANIFEST_BYTES)
        self.state = state
        self.process_runner = process_runner
        self.ttl_seconds = max(0.0, float(ttl_seconds))

    def _inputs(self, names: tuple[str, ...]) -> dict:
        files = {}
        for name in names:
            try:
                files[name] = self.fs.read_prefix(name, max_bytes=_MAX_MANIFEST_BYTES)
            except (OSError, ValueError):
                continue
        return files

    @staticmethod
    def _fingerprint(data: dict) -> str:
        entries = tuple(
            (key, item.sha256, item.size, None if item.complete else item.mtime_ns)
            for key, item in sorted(data.items())
        )
        return hashlib.sha256(repr(entries).encode()).hexdigest()

    def snapshot(self) -> EnvironmentSnapshot:
        started = time.monotonic()
        # Never share a cached observation with a differently scoped runtime.
        scope = getattr(self.state, "workspace_id", "")
        key = f"{self.fs.root}\0{scope}"
        lock = _WORKSPACE_LOCKS[hash(key) % len(_WORKSPACE_LOCKS)]
        if not lock.acquire(timeout=0.05):
            return EnvironmentSnapshot({}, (time.monotonic() - started) * 1000, False)
        try:
            return self._snapshot(key, started)
        finally:
            lock.release()

    def _snapshot(self, key: str, started: float) -> EnvironmentSnapshot:
        manifests = {kind: self._inputs(paths) for kind, (paths, _) in _PROJECTS.items()}
        active = {kind for kind, data in manifests.items() if data}
        if not active and not (self.fs.root / ".git").is_dir():
            return EnvironmentSnapshot({}, (time.monotonic() - started) * 1000, True)
        db = self._inputs(_DB_HINTS)
        with _LOCK:
            cached = _CACHE.get(key)
        if cached is None and self.state is not None:
            cached = _state_call(self.state.get, _STATE_KEY)
        cached = cached if isinstance(cached, dict) else {}
        fingerprint = {group: self._fingerprint(manifests[group]) for group in active}
        fingerprint["database"] = self._fingerprint(db)
        fingerprint["host"] = "git" if self.process_runner is not None else "no-runner"
        now = time.time()
        ttl = self.ttl_seconds
        groups = {
            group: old
            for group, signature in fingerprint.items()
            if isinstance(old := cached.get(group), dict)
            and old.get("fingerprint") == signature
            and isinstance(old.get("facts"), dict)
            and isinstance(old.get("observed"), (int, float))
            and 0 <= now - old["observed"] < ttl
        }
        changed = set(fingerprint) - groups.keys()
        probes = 0
        if changed:
            requested = {
                tool
                for group in changed & active for tool in _PROJECTS[group][1]
            }
            if "host" in changed:
                requested.add("bwrap")
            executor = ThreadPoolExecutor(max_workers=min(8, len(requested) + 1))
            try:
                jobs = {name: executor.submit(_version, name, self.fs.root) for name in sorted(requested)}
                if "host" in changed:
                    jobs["git"] = executor.submit(_git_state, self.fs.root, self.process_runner)
                done, _ = wait(jobs.values(), timeout=max(0.0, started + _FOREGROUND_BUDGET - time.monotonic()))
                probes = len(done)
                values = {name: future.result() if future in done else "unavailable"
                          for name, future in jobs.items()}
            finally:
                executor.shutdown(wait=False, cancel_futures=True)

            for group in changed:
                if group in active:
                    facts = {("python" if name == "python3" else name): values[name]
                             for name in _PROJECTS[group][1]}
                    if group == "maven":
                        facts["maven_cache_path"] = f"{MAVEN_CACHE_DIR}/repository"
                elif group == "database":
                    facts = _database_hint(db)
                else:
                    bwrap = values["bwrap"]
                    supported = bwrap != "unavailable" and tuple(map(int, bwrap.split("."))) >= (0, 12)
                    facts = {"git_status": values["git"], "bubblewrap": bwrap,
                             "bubblewrap_version_at_least_0_12": str(supported).lower()}
                    # Capabilities are hints, not live backend selection or grants.
                    if os.environ.get("KITT_SANDBOX_BROKER_SOCKET"):
                        facts["broker"] = "configured_not_verified"
                    if _system_binary("docker", self.fs.root):
                        facts["docker"] = "installed_images_not_probed"
                    if Path("/sys/module/apparmor").is_dir():
                        facts["apparmor"] = "present_policy_not_probed"
                groups[group] = {"fingerprint": fingerprint[group], "observed": now, "facts": facts}

        with _LOCK:
            _CACHE[key] = groups
            _CACHE.move_to_end(key)
            if len(_CACHE) > 64:
                _CACHE.popitem(last=False)
        if self.state is not None and (changed or set(groups) != set(cached)):
            _state_call(_persist_snapshot, self.state, groups, now, ttl)
        facts = {key: value for group in sorted(groups) for key, value in groups[group]["facts"].items()}
        if active:
            facts["build_tools"] = ",".join(sorted(active))
        if "maven" in active:
            facts["maven_cache"] = _maven_cache(self.fs)
        if active:
            from kitt.runtime.operations import project_tool_wire_enabled

            if project_tool_wire_enabled():
                from kitt.tools.build_detector import BuildDetector

                plans = BuildDetector(str(self.fs.root)).project_steps()
                for kind, operation in (("compile", "project.build"), ("test", "project.test")):
                    families = sorted(family for family, steps in plans.items() if any(step.kind == kind for step in steps))
                    if families:
                        # Shell aliases use a literal name (and optional
                        # toolchain); constrained JSON uses the same op name.
                        facts[operation] = ",".join(families)
        return EnvironmentSnapshot(facts, (time.monotonic() - started) * 1000, not changed, probes)
