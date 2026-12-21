"""Maven-specific command and cache conventions for governed builds."""
from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Sequence

MAVEN_CACHE_DIR = ".kitt-maven-cache"
_CACHE_OPTION = "-Dmaven.repo.local"
_MAVEN_TOOLS = frozenset({"mvn", "mvnw", "mvn.cmd", "mvnw.cmd"})
_MAVEN_EXECUTABLE = r"(?:[\w./-]+/)?mvnw?(?:\.cmd)?"
_MAVEN_COMMAND = re.compile(
    r"(?:^|[;\n&|])\s*(?:[A-Za-z_]\w*=\S+\s+)*" + _MAVEN_EXECUTABLE + r"(?=\s|$)"
)
_MAVEN_START = re.compile(r"^\s*" + _MAVEN_EXECUTABLE + r"(?=\s|$)")
_VALIDATION_PHASE = re.compile(
    r"(?:^|\s)(?:compile|test|verify|package|integration-test|install)(?=\s|[;&|]|$)",
)


def invokes_maven(argv: Sequence[str]) -> bool:
    return bool(argv and argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower() in _MAVEN_TOOLS)


def is_maven_validation(argv: Sequence[str], script: str | None = None) -> bool:
    if script is None:
        return invokes_maven(argv) and bool(_VALIDATION_PHASE.search(" ".join(argv[1:])))
    return any(
        _VALIDATION_PHASE.search(re.split(r"[;\n&|]", script[m.end():], maxsplit=1)[0])
        for m in _MAVEN_COMMAND.finditer(script)
    )


def has_repository_override(argv: Sequence[str]) -> bool:
    if len(argv) == 3 and argv[1] in {"-c", "-lc"}:
        # A literal override in a compound script suppresses the env CLI
        # default. The JVM still provides a fallback to other invocations.
        return bool(re.search(r"(?<![\w.-])-Dmaven\.repo\.local(?:=|[\s\"']|$)", argv[2]))
    return any(arg == _CACHE_OPTION or arg.startswith(_CACHE_OPTION + "=") for arg in argv[1:])


def with_workspace_repository(argv: Sequence[str], root: Path) -> list[str]:
    """Supply a cache in the mounted workspace, not the user's Maven home."""
    if not invokes_maven(argv) or any(
        arg == _CACHE_OPTION or arg.startswith(_CACHE_OPTION + "=") for arg in argv[1:]
    ):
        return list(argv)
    if any(arg in {"-v", "--version", "-h", "--help"} for arg in argv[1:]):
        return list(argv)
    return [argv[0], f"{_CACHE_OPTION}={root / MAVEN_CACHE_DIR / 'repository'}", *argv[1:]]


def workspace_maven_script(script: str, root: Path) -> str:
    """Add the default only to a standalone, literal Maven command."""
    clean = script.strip()
    # Redirection of stderr to stdout preserves the Maven process status.
    literal = re.sub(r"[ 	]+2>&1$", "", clean)
    match = _MAVEN_START.match(literal)
    if not match or any(c in literal for c in "\n\r;&|<>()`$*?[]{}"):
        return script
    try:
        argv = shlex.split(literal)
    except ValueError:
        return script
    rewritten = with_workspace_repository(argv, root)
    if rewritten == argv:
        return script
    # Keep original quoting and expansions in the arguments. Only insert the
    # host-selected, shell-quoted cache flag after the known executable.
    return clean[:match.end()] + " " + shlex.quote(rewritten[1]) + clean[match.end():]

_TERMINAL_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def sandbox_home_cache_blocker(output: str, *, home: str = "") -> tuple[str, str] | None:
    clean = _TERMINAL_CSI.sub("", output).casefold().replace("\\", "/")
    root = home.rstrip("/").casefold().replace("\\", "/")
    denied = any(term in clean for term in (
        "permission denied", "permissão negada", "accessdeniedexception", "read-only file system",
    ))
    if "non-readable settings" in clean or (root and root + "/" in clean and denied):
        return (
            "SANDBOX_HOME_CACHE_DENIED",
            "The build tried to use settings or cache outside its sandbox defaults. "
            "Use the workspace toolchain profile; never read or copy host credentials. "
            "An operator can configure a sanitized HTTPS mirror or prepare the offline cache.",
        )
    return None


def maven_environment_blocker(
    output: str, *, network_isolated: bool, home: str = "",
) -> tuple[str, str] | None:
    """Explain Maven environmental failures without treating output as a pass."""
    blocked = sandbox_home_cache_blocker(output, home=home)
    if blocked is not None:
        return blocked
    lower = _TERMINAL_CSI.sub("", output).casefold()
    path_text = lower.replace("\\", "/")
    if (
        ("required docker toolchain image " in lower and "preload it" in lower)
        or "unrecognized broker action" in lower
    ):
        return (
            "MAVEN_SANDBOX_UNAVAILABLE",
            "Offline Maven verification requires a preinstalled Docker worker image "
            "and, when using the broker, a broker version that supports offline verification. "
            "Prepare the worker, then retry.",
        )
    if (
        "could not create local repository" in lower
        or ((".m2/" in path_text or MAVEN_CACHE_DIR in path_text) and any(
            text in lower for text in (
                "read-only file system", "sistema de arquivos somente para leitura",
                "accessdeniedexception", "permission denied",
            )
        ))
    ):
        return (
            "MAVEN_CACHE_UNWRITABLE",
            "Maven could not write its repository. Use a standalone mvn or ./mvnw "
            "command and ensure .kitt-maven-cache/repository is writable inside the workspace. "
            "Do not modify ~/.m2 or read its settings.xml.",
        )
    if re.search(
        r"(?:execvp [^\s]*mvnw?(?:\.cmd)?: (?:no such file or directory|permission denied)"
        r"|(?<!\S)[\"']?[^\s\"']*mvnw?(?:\.cmd)?[\"']?: (?:command )?not found)",
        lower,
    ):
        return (
            "MAVEN_EXECUTABLE_UNAVAILABLE",
            "Install Maven in the active sandbox worker, or provide an executable Maven wrapper "
            "with its distribution already provisioned.",
        )
    if any(text in lower for text in (
        "java_home is not defined correctly", "java_home is not set",
        "no compiler is provided in this environment", "invalid target release",
    )) or re.search(r"release version \S+ not supported", lower):
        return (
            "MAVEN_JDK_UNAVAILABLE",
            "Maven needs the project's JDK in the active sandbox worker. "
            "Select a compatible JDK; do not change the project's Java version to pass verification.",
        )
    if network_isolated and any(text in lower for text in (
        "in offline mode", "unknownhostexception", "temporary failure in name resolution",
        "name or service not known", "could not resolve host",
    )) and any(text in lower for text in (
        "could not resolve", "could not transfer", "non-resolvable", "maven",
    )):
        return (
            "MAVEN_DEPENDENCIES_UNAVAILABLE",
            "Maven dependencies are not available in this sandbox. Prime the workspace "
            "cache using an approved network-enabled Maven run, then retry offline. "
            "Do not retry unchanged or grant network access implicitly.",
        )
    return None
