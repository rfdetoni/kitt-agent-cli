"""Workspace-local defaults for toolchains in writable isolated workers."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from collections.abc import Sequence
from pathlib import Path, PurePath, PurePosixPath
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element, SubElement, tostring

from kitt.domain.maven import MAVEN_CACHE_DIR, has_repository_override
from kitt.security.control_plane import PRIVATE_TOOLCHAIN_CONFIG, PRIVATE_TOOLCHAIN_DIRECTORY
from kitt.security.workspace_fs import WorkspaceFileSystem

TOOLCHAIN_CACHE_DIR = ".kitt-toolchain-cache"
CONTAINER_HOME_ENV = {
    "HOME": "/home/kitt",
    "MAVEN_CONFIG": "/home/kitt/.m2",
    "GRADLE_USER_HOME": "/home/kitt/.gradle",
    "CARGO_HOME": "/home/kitt/.cargo",
}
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
    "python": ("pyproject.toml", "requirements.txt", "uv.lock"),
    "go": ("go.mod", "go.sum"),
}
_TOOL_FAMILIES = {
    "mvn": "maven", "mvnw": "maven", "gradle": "gradle", "gradlew": "gradle",
    "npm": "npm", "npx": "npm", "cargo": "cargo", "rustc": "cargo",
    "python": "python", "python3": "python", "pip": "python", "pip3": "python",
    "uv": "python", "uvx": "python", "go": "go", "dotnet": "dotnet", "nuget": "dotnet",
}
_TOOL_PATTERN = re.compile(r"(?:^|[;/\s&|])(?P<name>" + "|".join(_TOOL_FAMILIES) + r")\b")
_DOTNET_SUFFIXES = (".sln", ".slnx", ".csproj", ".fsproj", ".vbproj")
_MAX_PROJECT_ENTRIES = 128
_SCRUB_ENV = frozenset({
    "MAVEN_BASEDIR", "MAVEN_ARGS", "MAVEN_OPTS", "MAVEN_DEBUG_OPTS", "MAVEN_CONFIG",
    "MAVEN_USER_HOME", "MAVEN_SKIP_RC", "MAVEN_PROJECTBASEDIR", "GRADLE_USER_HOME",
    "GRADLE_OPTS", "JAVA_OPTS", "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS",
    "CARGO_HOME", "CARGO_BUILD_RUSTC", "CARGO_BUILD_RUSTC_WRAPPER", "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER",
    "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS",
    "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "RUSTUP_HOME",
    "VIRTUAL_ENV", "GOMODCACHE", "GOCACHE", "GOENV", "GOPATH", "GOBIN", "GOTOOLCHAIN",
    "PYTHONUSERBASE", "KITT_WORKSPACE_PACKAGE_BINS",
    "GOFLAGS", "GOWORK", "GOPROXY", "GOSUMDB", "GONOPROXY", "GOPRIVATE", "GONOSUMDB",
    "GOINSECURE", "GOVCS", "GOAUTH",
    "DOTNET_CLI_HOME",
})
_SCRUB_PREFIXES = ("NPM_CONFIG_", "CARGO_REGISTRY_", "CARGO_REGISTRIES_", "PIP_", "UV_", "NUGET_")


def sanitize_toolchain_environment(env: dict[str, str]) -> None:
    for name in tuple(env):
        normalized = name.upper()
        if normalized in _SCRUB_ENV or normalized.startswith(_SCRUB_PREFIXES):
            del env[name]


def _command_toolchains(argv: Sequence[str]) -> set[str]:
    from kitt.domain.shell_facade import shell_command_script

    script = shell_command_script(argv)
    arguments = script[:8192] if script else argv[0] if argv else ""
    return {_TOOL_FAMILIES[match["name"]] for match in _TOOL_PATTERN.finditer(arguments)}


def detect_toolchains(root: Path, cwd: Path, argv: Sequence[str] = ()) -> tuple[str, ...]:
    found = _command_toolchains(argv)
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
    if "dotnet" not in found and any(_has_dotnet_manifest(place) for place in directories):
        found.add("dotnet")
    return tuple(sorted(found))


def retained_shell_toolchains(root: Path, cwd: Path) -> tuple[str, ...]:
    # A shell can create a project or install a CLI before a manifest exists.
    # Set workspace-local defaults once at shell startup, not on each frame.
    return tuple(sorted(set(detect_toolchains(root, cwd)) |
                        {"npm", "python", "cargo", "go", "gradle", "dotnet"}))


def _has_dotnet_manifest(directory: Path) -> bool:
    try:
        with os.scandir(directory) as entries:
            found = False
            for index, entry in enumerate(entries):
                if index >= _MAX_PROJECT_ENTRIES:
                    # Do not let iteration order decide in an oversized directory.
                    return False
                if not found and entry.name.lower().endswith(_DOTNET_SUFFIXES):
                    found = entry.is_file(follow_symlinks=False)
            return found
    except OSError:
        return False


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


def _workspace_cache_environment(
    root: Path, guest_root: PurePath, toolchains: tuple[str, ...], *, network_isolated: bool,
    guest_home: str, sealed_npm_config: bool,
) -> dict[str, str]:
    env: dict[str, str] = {}
    cache = guest_root / TOOLCHAIN_CACHE_DIR
    cache_families = [name for name in toolchains if name != "maven"]
    if cache_families:
        fs = WorkspaceFileSystem(root)
        children = {"npm": ("global",), "python": ("uv", "pip", "user"),
                    "go": ("modules", "build", "bin"), "dotnet": ("packages", "http")}
        for name in cache_families:
            directories = tuple(f"{name}/{child}" for child in children[name]) if name in children else (name,)
            for rel in directories:
                fs.create_directory(f"{TOOLCHAIN_CACHE_DIR}/{rel}", parents=True, exist_ok=True)
    if "gradle" in toolchains:
        env["GRADLE_USER_HOME"] = str(cache / "gradle")
    if "npm" in toolchains:
        # Ordinary npm config writes belong to the private guest HOME, not
        # /dev/null (npm config set tries to chmod it) or the host's .npmrc.
        # Host-controlled recovery/validation must not import mutable config
        # from an earlier worker command. npm 11 requires distinct paths;
        # /dev/null/kitt cannot exist and npm ignores ENOTDIR there.
        env.update(npm_config_cache=str(cache / "npm"), npm_config_prefix=str(cache / "npm" / "global"),
                   npm_config_userconfig="/dev/null" if sealed_npm_config else f"{guest_home}/.npmrc",
                   npm_config_globalconfig="/dev/null/kitt", npm_config_color="false")
    if "cargo" in toolchains:
        env.update(CARGO_HOME=str(cache / "cargo"), CARGO_TERM_COLOR="never")
    if "python" in toolchains:
        python = cache / "python"
        env.update(UV_CACHE_DIR=str(python / "uv"), UV_PYTHON_DOWNLOADS="never",
                   PIP_CACHE_DIR=str(python / "pip"), PIP_CONFIG_FILE="/dev/null",
                   PIP_DISABLE_PIP_VERSION_CHECK="1", PYTHONUSERBASE=str(python / "user"))
    if "go" in toolchains:
        go = cache / "go"
        env.update(GOMODCACHE=str(go / "modules"), GOCACHE=str(go / "build"),
                   GOENV="off", GOTOOLCHAIN="local", GOBIN=str(go / "bin"))
    if "dotnet" in toolchains:
        dotnet = cache / "dotnet"
        env.update(NUGET_PACKAGES=str(dotnet / "packages"), NUGET_HTTP_CACHE_PATH=str(dotnet / "http"),
                   DOTNET_CLI_TELEMETRY_OPTOUT="1")
    package_bins = {"npm": cache / "npm" / "global" / "bin",
                    "python": cache / "python" / "user" / "bin",
                    "cargo": cache / "cargo" / "bin", "go": cache / "go" / "bin"}
    if bins := [str(package_bins[family]) for family in toolchains if family in package_bins]:
        env["KITT_WORKSPACE_PACKAGE_BINS"] = ":".join(bins)
    if network_isolated:
        for family, name, value in (
            ("cargo", "CARGO_NET_OFFLINE", "true"), ("npm", "npm_config_offline", "true"),
            ("python", "UV_OFFLINE", "true"), ("python", "PIP_NO_INDEX", "1"),
            ("go", "GOPROXY", "off"),
        ):
            if family in toolchains:
                env[name] = value
    return env


def _go_recovery_environment(argv: Sequence[str], *, network_isolated: bool) -> dict[str, str]:
    # Explicit, pre-installed Go plus public checksum-verified module proxy.
    # Never invoke VCS clients, use host credentials, or auto-download Go.
    argv = tuple(argv)
    online = len(argv) == 4 and argv[:3] == ("go", "mod", "download") and re.fullmatch(
        r"-modfile=\.kitt-toolchain-cache/go/modules/kitt-recovery-[a-f0-9]{32}\.mod", argv[3],
    )
    offline = argv in {("go", "test", "-mod=readonly", "./..."), ("go", "vet", "-mod=readonly", "./...")}
    if online or offline:
        return {
            "GOWORK": "off", "GOTOOLCHAIN": "local", "GOVCS": "*:off",
            "GOPROXY": "off" if network_isolated else "https://proxy.golang.org",
            "GOSUMDB": "sum.golang.org", "GOPRIVATE": "", "GONOPROXY": "none",
            "GONOSUMDB": "none", "GOAUTH": "off", "GOFLAGS": "", "GOINSECURE": "",
        }
    return {}


def container_toolchain_environment(
    root: Path, cwd: Path, argv: Sequence[str], *, writable: bool, network_isolated: bool,
    sealed_npm_config: bool = False,
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Return fixed env overrides on the existing /workspace bind, never a host-home mount."""
    if not writable:
        return {}, ()
    # Retained shells need package defaults before a manifest exists. Do not
    # create caches for ordinary direct Git/inspection commands.
    families = (retained_shell_toolchains(root, cwd) if tuple(argv) == ("sh",)
                else tuple(sorted(_command_toolchains(argv))))
    guest_root = PurePosixPath("/workspace")
    env = _workspace_cache_environment(
        root, guest_root, families, network_isolated=network_isolated,
        guest_home=CONTAINER_HOME_ENV["HOME"], sealed_npm_config=sealed_npm_config,
    )
    env.update(_go_recovery_environment(argv, network_isolated=network_isolated))
    if "maven" in families:
        fs = WorkspaceFileSystem(root)
        for member in ("repository", "wrapper-home"):
            fs.create_directory(f"{MAVEN_CACHE_DIR}/{member}", parents=True, exist_ok=True)
        repo = guest_root / MAVEN_CACHE_DIR / "repository"
        flags = ["-B", "-ntp"]
        if network_isolated:
            flags.append("-o")
        if tuple(argv) != ("sh",) and not has_repository_override(argv):
            flags.append(f"-Dmaven.repo.local={repo}")
        env.update(
            MAVEN_ARGS=" ".join(flags),
            MAVEN_OPTS=f"-Duser.home=/home/kitt -Dmaven.repo.local={repo} -Dstyle.color=never -Djansi.force=false",
            MAVEN_SKIP_RC="1",
            MAVEN_USER_HOME=str(guest_root / MAVEN_CACHE_DIR / "wrapper-home"),
        )
    return env, families


def container_env_arguments(values: dict[str, str]) -> list[str]:
    """Docker run and exec take the same explicit env argument syntax."""
    return [part for name, value in values.items() for part in ("--env", f"{name}={value}")]


def bubblewrap_toolchain_profile(
    root: Path, scratch: Path, argv: Sequence[str], toolchains: tuple[str, ...], *,
    network_isolated: bool, ephemeral_maven_settings: bool = False, sealed_npm_config: bool = False,
) -> tuple[list[str], dict[str, str]]:
    """Return added mounts and sanitized environment; no writable host bind is added."""
    arguments = ["--dir", _GUEST_HOME]
    env = {
        "HOME": _GUEST_HOME,
        "XDG_CONFIG_HOME": f"{_GUEST_HOME}/config",
        "XDG_CACHE_HOME": f"{_GUEST_HOME}/cache",
        "XDG_DATA_HOME": f"{_GUEST_HOME}/data",
    }
    env.update(_workspace_cache_environment(
        root, root, toolchains, network_isolated=network_isolated,
        guest_home=_GUEST_HOME, sealed_npm_config=sealed_npm_config,
    ))
    env.update(_go_recovery_environment(argv, network_isolated=network_isolated))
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
