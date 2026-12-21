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

def maven_environment_blocker(output: str, *, network_isolated: bool) -> tuple[str, str] | None:
    """Explain Maven environmental failures without treating output as a pass."""
    lower = output.casefold()
    if (".m2/" in lower or MAVEN_CACHE_DIR in lower) and any(text in lower for text in (
        "read-only file system", "sistema de arquivos somente para leitura",
        "accessdeniedexception", "permission denied",
    )):
        return (
            "MAVEN_CACHE_UNWRITABLE",
            "Maven could not write its repository. Run mvn or ./mvnw as a standalone "
            "command to use the workspace cache; do not modify ~/.m2 or read its settings.xml.",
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
