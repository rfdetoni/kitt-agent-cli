"""Workspace-local defaults for toolchains in a writable Bubblewrap worker."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from pathlib import Path
from typing import Sequence
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element, SubElement, tostring

from kitt.domain.maven import MAVEN_CACHE_DIR, has_repository_override
from kitt.security.control_plane import PRIVATE_TOOLCHAIN_CONFIG, PRIVATE_TOOLCHAIN_DIRECTORY
from kitt.security.workspace_fs import WorkspaceFileSystem

TOOLCHAIN_CACHE_DIR = ".kitt-toolchain-cache"
_SETTINGS_PATH = f"{PRIVATE_TOOLCHAIN_DIRECTORY}/maven/settings.xml"
_EMPTY_SETTINGS = b"<settings/>\n"
_MAX_CONFIG = 8192
# Maven's launcher word-splits MAVEN_ARGS. Fixed guest-only names also
# work when any component of the actual workspace path contains whitespace.
GUEST_MAVEN_SETTINGS = "/tmp/kitt-toolchain-settings.xml"
GUEST_MAVEN_REPOSITORY = "/tmp/kitt-maven-repository"
_GUEST_HOME = "/tmp/kitt-toolchain-home"
_SAFE_NAME = re.compile(r"[A-Za-z0-9._*-]{1,64}")
_PROJECT_MARKERS = {
    "maven": ("pom.xml", "mvnw"),
    "gradle": ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "gradlew"),
    "npm": ("package.json",),
    "cargo": ("Cargo.toml",),
}
_TOOL_PATTERN = re.compile(
    r"(?:^|[;/\s&|])(?P<name>mvnw?|gradlew?|npm|npx|cargo|rustc)\b"
)
_TOOL_FAMILIES = {
    "mvn": "maven", "mvnw": "maven", "gradle": "gradle", "gradlew": "gradle",
    "npm": "npm", "npx": "npm", "cargo": "cargo", "rustc": "cargo",
}
_SCRUB_ENV = frozenset({
    "MAVEN_BASEDIR", "MAVEN_ARGS", "MAVEN_OPTS", "MAVEN_DEBUG_OPTS", "MAVEN_CONFIG",
    "MAVEN_USER_HOME", "MAVEN_SKIP_RC", "MAVEN_PROJECTBASEDIR", "GRADLE_USER_HOME",
    "GRADLE_OPTS", "JAVA_OPTS", "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS",
    "CARGO_HOME", "CARGO_BUILD_RUSTC", "CARGO_BUILD_RUSTC_WRAPPER", "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER",
    "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS",
    "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "RUSTUP_HOME",
})
_SCRUB_PREFIXES = ("NPM_CONFIG_", "CARGO_REGISTRY_", "CARGO_REGISTRIES_")


def sanitize_toolchain_environment(env: dict[str, str]) -> None:
    for name in tuple(env):
        normalized = name.upper()
        if normalized in _SCRUB_ENV or normalized.startswith(_SCRUB_PREFIXES):
            del env[name]


def detect_toolchains(root: Path, cwd: Path, argv: Sequence[str] = ()) -> tuple[str, ...]:
    from kitt.domain.shell_facade import shell_command_script

    script = shell_command_script(argv)
    arguments = script[:8192] if script else argv[0] if argv else ""
    found = {_TOOL_FAMILIES[match["name"]] for match in _TOOL_PATTERN.finditer(arguments)}
    directories = [root]
    if cwd.is_relative_to(root):
        for directory in (cwd, *cwd.parents[:16]):
            if directory == root or not directory.is_relative_to(root):
                break
            directories.append(directory)
    for family, names in _PROJECT_MARKERS.items():
        if family not in found and any(
            not (entry := place / marker).is_symlink() and entry.is_file()
            for place in directories for marker in names
        ):
            found.add(family)
    return tuple(sorted(found))


def _configuration(fs: WorkspaceFileSystem) -> bytes:
    try:
        raw = fs.read(PRIVATE_TOOLCHAIN_CONFIG, max_bytes=_MAX_CONFIG).content
    except FileNotFoundError:
        return _EMPTY_SETTINGS
    try:
        config = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid operator .kitt/toolchain.json") from exc
    if not isinstance(config, dict) or set(config) - {"maven"}:
        raise ValueError("Toolchain configuration permits only a Maven mirror catalog")
    maven = config.get("maven", {})
    if not isinstance(maven, dict) or set(maven) - {"mirrors"}:
        raise ValueError("Maven toolchain configuration permits only public mirror descriptors")
    mirrors = maven.get("mirrors", [])
    if not isinstance(mirrors, list) or len(mirrors) > 8:
        raise ValueError("Maven mirror catalog must be an array of at most eight entries")
    if not mirrors:
        return _EMPTY_SETTINGS
    settings = Element("settings")
    output = SubElement(settings, "mirrors")
    names = set()
    for item in mirrors:
        if not isinstance(item, dict) or set(item) != {"id", "url", "mirror_of"}:
            raise ValueError("Maven mirror requires id, url and mirror_of; credentials are not allowed")
        name, url, matched = item["id"], item["url"], item["mirror_of"]
        if not all(isinstance(value, str) for value in (name, url, matched)):
            raise ValueError("Maven mirror values must be strings")
        if (not _SAFE_NAME.fullmatch(name) or name in names or not 0 < len(matched) <= 256
                or not re.fullmatch(r"[A-Za-z0-9._*,! -]+", matched)):
            raise ValueError("Invalid Maven mirror id or selector")
        try:
            uri = urlsplit(url)
            if (
                len(url) > 512 or not url.isascii() or any(c in url for c in "$\\\r\n\t ")
                or uri.scheme != "https" or not uri.hostname or uri.username or uri.password
                or "@" in uri.netloc or uri.query or uri.fragment
            ):
                raise ValueError
        except ValueError:
            raise ValueError("Maven mirror must be an HTTPS URL without credentials, query or fragment") from None
        names.add(name)
        mirror = SubElement(output, "mirror")
        for key, text in (("id", name), ("url", url), ("mirrorOf", matched)):
            SubElement(mirror, key).text = text
    return tostring(settings, encoding="utf-8") + b"\n"


class MavenSettingsPreparationDenied(PermissionError):
    """Trusted pre-spawn failure; no guest process has been started."""


def _materialize_maven_settings(fs: WorkspaceFileSystem, payload: bytes) -> None:
    root = fs.root
    fs.create_directory(f"{PRIVATE_TOOLCHAIN_DIRECTORY}/maven", parents=True, exist_ok=True)
    try:
        current = fs.read(_SETTINGS_PATH, max_bytes=_MAX_CONFIG)
    except FileNotFoundError:
        current = None
    actual = root / _SETTINGS_PATH
    if current is None or current.content != payload or stat.S_IMODE(actual.lstat().st_mode) != 0o600:
        try:
            fs.atomic_write(_SETTINGS_PATH, payload, expected_exists=current is not None,
                            expected_sha256=current.sha256 if current else None)
        except (FileExistsError, ValueError):
            # Concurrent worker startup can generate the same sealed settings.
            if fs.read(_SETTINGS_PATH, max_bytes=_MAX_CONFIG).content != payload:
                raise


def _prepare_maven_settings(root: Path, scratch: Path, *, ephemeral: bool = False) -> Path:
    fs = WorkspaceFileSystem(root, host_toolchain_state=True)
    payload = _configuration(fs)
    fs.create_directory(f"{MAVEN_CACHE_DIR}/repository", parents=True, exist_ok=True)
    fs.create_directory(f"{MAVEN_CACHE_DIR}/wrapper-home", parents=True, exist_ok=True)
    if not ephemeral:
        try:
            _materialize_maven_settings(fs, payload)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EROFS, errno.EPERM}:
                raise
            raise MavenSettingsPreparationDenied(
                "Workspace toolchain settings cannot be written before startup."
            ) from exc
    # The model never sees this content and cannot modify the snapshot by
    # writing through an alias: only the separate child scratch is mounted rw.
    staged = scratch / "maven-settings.xml"
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(payload)
    return staged


def bubblewrap_toolchain_profile(
    root: Path, scratch: Path, argv: Sequence[str], toolchains: tuple[str, ...], *,
    network_isolated: bool, ephemeral_maven_settings: bool = False,
) -> tuple[list[str], dict[str, str]]:
    """Return added mounts and sanitized environment; no writable host bind is added."""
    arguments = ["--dir", _GUEST_HOME]
    env = {
        "HOME": _GUEST_HOME,
        "XDG_CONFIG_HOME": f"{_GUEST_HOME}/config",
        "XDG_CACHE_HOME": f"{_GUEST_HOME}/cache",
        "XDG_DATA_HOME": f"{_GUEST_HOME}/data",
    }
    cache = root / TOOLCHAIN_CACHE_DIR
    cache_families = [name for name in toolchains if name != "maven"]
    if cache_families:
        fs = WorkspaceFileSystem(root)
        for name in cache_families:
            fs.create_directory(f"{TOOLCHAIN_CACHE_DIR}/{name}", parents=True, exist_ok=True)
    if "gradle" in toolchains:
        env["GRADLE_USER_HOME"] = str(cache / "gradle")
    if "npm" in toolchains:
        env.update(npm_config_cache=str(cache / "npm"), npm_config_userconfig="/dev/null",
                   npm_config_globalconfig="/dev/null", npm_config_color="false")
    if "cargo" in toolchains:
        env.update(CARGO_HOME=str(cache / "cargo"), CARGO_TERM_COLOR="never")
    if "maven" in toolchains:
        staged = _prepare_maven_settings(root, scratch, ephemeral=ephemeral_maven_settings)
        arguments += ["--ro-bind", str(staged), GUEST_MAVEN_SETTINGS,
                      "--symlink", str(root / MAVEN_CACHE_DIR / "repository"), GUEST_MAVEN_REPOSITORY]
        flags = ["-B", "-ntp", "-s", GUEST_MAVEN_SETTINGS, "-gs", GUEST_MAVEN_SETTINGS]
        if network_isolated:
            flags.append("-o")
        if tuple(argv) != ("sh",) and not has_repository_override(argv):
            flags.append(f"-Dmaven.repo.local={GUEST_MAVEN_REPOSITORY}")
        env.update(
            MAVEN_ARGS=" ".join(flags),
            # JVM fallback for older Maven, or a retained shell whose future
            # commands may set an explicit -Dmaven.repo.local on the CLI.
            MAVEN_OPTS=f"-Duser.home={_GUEST_HOME} -Dmaven.repo.local={GUEST_MAVEN_REPOSITORY} "
                       "-Dstyle.color=never -Djansi.force=false",
            MAVEN_SKIP_RC="1",
            MAVEN_USER_HOME=str(root / MAVEN_CACHE_DIR / "wrapper-home"),
        )
    return arguments, env
