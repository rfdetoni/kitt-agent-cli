"""Compact only attributable, complete registry version observations.

Registry output is data, not authority to change a requested pin or to infer
compatibility between different packages. No registry command is executed here.
"""
from __future__ import annotations

import hashlib
import json
import re
import shlex
from dataclasses import dataclass

from kitt.domain.shell_facade import shell_command_script

_PACKAGE = r"(?:@[a-z0-9._-]+/)?[a-z0-9._-]+"
_SPEC = re.compile(rf"(?P<name>{_PACKAGE})(?:@(?P<selector>[A-Za-z0-9.*^~<>=|+ -]+))?")
_SEMVER = re.compile(
    r"(0|[1-9][0-9]{0,11})\.(0|[1-9][0-9]{0,11})\.(0|[1-9][0-9]{0,11})"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
)
_LABELED = re.compile(rf"(?P<name>{_PACKAGE})@(?P<version>[^\s]+)[ \t]+'(?P<value>[^']+)'")
# Only literal words, not expansions, redirects, pipes, shell functions or
# substitutions. Quoted version ranges can contain npm's comparison operators.
_WORD = r"""(?:'[A-Za-z0-9@/._^~+=,<>*| -]+'|"[A-Za-z0-9@/._^~+=,<>*| -]+"|[A-Za-z0-9@/._^~+=,-]+)"""
_COMMAND = re.compile(rf"{_WORD}(?:[ \t]+{_WORD}){{3,5}}")
_GO_MODULE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,255}")
_MAX_OUTPUT = 128 * 1024


@dataclass(frozen=True)
class _Query:
    spec: str
    name: str
    selector: str | None
    json_mode: bool


def _version_key(version: str):
    match = _SEMVER.fullmatch(version) if len(version) <= 256 else None
    if not match:
        return None
    prerelease = match[4]
    parts = []
    for part in prerelease.split(".") if prerelease else ():
        if part.isdigit():
            if len(part) > 1 and part.startswith("0"):
                return None
            parts.append((0, int(part)))
        else:
            parts.append((1, part))
    return (int(match[1]), int(match[2]), int(match[3]), prerelease is None, tuple(parts))


def _literal_commands(argv: list[str]) -> list[list[str]] | None:
    script = shell_command_script(argv)
    if script is None:
        return [argv]
    if len(script) > 4096 or not script.lstrip().startswith(("npm ", "go ", "pip ", "pip3 ", "python ", "python3 ")):
        return None
    segments = [segment.strip(" \t") for segment in script.split("&&")]
    if not 1 <= len(segments) <= 12 or any(not _COMMAND.fullmatch(segment) for segment in segments):
        return None
    return [shlex.split(segment) for segment in segments]


def _npm_queries(commands: list[list[str]]) -> list[_Query] | None:
    queries = []
    for command in commands:
        if not command or command[0] not in {"npm", "npm.cmd", "npm.exe"}:
            return None
        args = command[1:]
        json_mode = "--json" in args
        if json_mode:
            args = [arg for arg in args if arg != "--json"]
            if len(command) != 5:
                return None
        if len(args) != 3 or args[0] not in {"view", "info", "show"} or args[2] != "version":
            return None
        spec = args[1]
        match = _SPEC.fullmatch(spec) if len(spec) <= 256 else None
        if not match:
            return None
        queries.append(_Query(spec, match["name"], match["selector"], json_mode))
    return queries or None


def _npm_versions(queries: list[_Query], output: str) -> list[list[str]] | None:
    if all(query.json_mode for query in queries):
        decoder = json.JSONDecoder()
        remaining = output.lstrip()
        groups = []
        for _ in queries:
            try:
                value, end = decoder.raw_decode(remaining)
            except (ValueError, RecursionError):
                return None
            versions = [value] if isinstance(value, str) else value
            if not isinstance(versions, list) or not versions or not all(isinstance(item, str) for item in versions):
                return None
            groups.append(versions)
            remaining = remaining[end:].lstrip()
        return groups if not remaining else None
    if any(query.json_mode for query in queries):
        return None

    # Text mode: multiple matches carry a package@version label; singleton
    # matches are bare versions. In a literal && batch each query MUST emit
    # exactly one contiguous group, with no missing/extra/malformed output.
    if len({query.name for query in queries}) != len(queries):
        return None
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    position = 0
    groups = []
    for query in queries:
        if position >= len(lines):
            return None
        versions = []
        while position < len(lines):
            label = _LABELED.fullmatch(lines[position])
            if not label or label["name"] != query.name:
                break
            if label["version"] != label["value"]:
                return None
            versions.append(label["version"])
            position += 1
        if not versions:
            # A bare scalar occupies exactly one command's result in order.
            # Never assign a bare list of versions to a package by guessing.
            versions = [lines[position]]
            position += 1
        groups.append(versions)
    return groups if position == len(lines) else None


def _summary(spec: str, versions: list[str], *, selector: str | None = None, prefix: str = "") -> str | None:
    keyed = []
    for version in versions:
        if not version.startswith(prefix) or (key := _version_key(version[len(prefix):])) is None:
            return None
        keyed.append((key, version))
    if not keyed:
        return None
    # A pin must never be silently replaced with a different observed version.
    if selector and _version_key(selector) is not None and set(versions) != {selector}:
        return None
    # npm resolves ranges; we do not implement a second semver resolver. For
    # plain numeric selectors, reject an inconsistent response defensively.
    if selector and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", selector):
        wanted = tuple(map(int, selector.split(".")))
        if any(key[:len(wanted)] != wanted for key, _ in keyed):
            return None
    parts = []
    for stable, name in ((True, "highest stable"), (False, "highest prerelease")):
        candidates = [(key, version) for key, version in keyed if key[3] == stable]
        if candidates:
            highest = max(key for key, _ in candidates)
            ties = sorted({version for key, version in candidates if key == highest})
            if len(ties) > 4:
                return None
            parts.append(f"{name}={', '.join(ties)}")
    return f"{spec}: {'; '.join(parts)} ({len(versions)} observed)"


_PIP_VERSION = re.compile(r"[0-9][A-Za-z0-9.!+_-]{0,255}")
_PIP_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def _pip_observation(command: list[str], stdout: str) -> str | None:
    # pip itself already applies PEP 440, interpreter constraints and its
    # prerelease policy. Preserve its explicitly reported latest, never rank
    # those versions with npm's SemVer rules.
    if command[:3] in (["python", "-m", "pip"], ["python3", "-m", "pip"]):
        command = ["pip", *command[3:]]
    if (len(command) != 4 or command[0] not in {"pip", "pip3"}
            or command[1:3] != ["index", "versions"] or not _PIP_NAME.fullmatch(command[3])):
        return None
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if len(lines) < 2 or not lines[1].startswith("Available versions: "):
        return None
    latest = re.fullmatch(r"([A-Za-z0-9._-]+) \(([^()]+)\)", lines[0])
    def normalize(name):
        return re.sub(r"[-_.]+", "-", name).lower()
    if not latest or normalize(latest[1]) != normalize(command[3]):
        return None
    versions = [value.strip() for value in lines[1].removeprefix("Available versions: ").split(",")]
    if not versions or versions[0] != latest[2] or any(not _PIP_VERSION.fullmatch(value) for value in versions):
        return None
    extras = []
    for line in lines[2:]:
        if line.startswith("INSTALLED: ") and _PIP_VERSION.fullmatch(line.removeprefix("INSTALLED: ")):
            extras.append(line)
        elif line == f"LATEST: {latest[2]}":
            continue
        else:
            return None
    return f"{command[3]}: pip reported latest={latest[2]} ({len(versions)} observed)" + (
        "; " + "; ".join(extras) if extras else ""
    )


def compact_registry_versions(argv: list[str], stdout: str, stderr: str, returncode: int):
    """Return a truthful compact projection, or None for any ambiguous shape."""
    if returncode != 0 or stderr or not stdout or len(stdout) > _MAX_OUTPUT:
        return None
    commands = _literal_commands(argv)
    if not commands:
        return None
    queries = _npm_queries(commands)
    if queries is not None:
        groups = _npm_versions(queries, stdout)
        if groups is None:
            return None
        summaries = [_summary(query.spec, versions, selector=query.selector)
                     for query, versions in zip(queries, groups, strict=True)]
    elif len(commands) == 1:
        command = commands[0]
        if (len(command) == 5 and command[:4] == ["go", "list", "-m", "-versions"]
                and _GO_MODULE.fullmatch(command[4])):
            words = stdout.split()
            if not words or words[0] != command[4]:
                return None
            summaries = [_summary(command[4], words[1:], prefix="v")]
        else:
            summaries = [_pip_observation(command, stdout)]
    else:
        return None
    if any(summary is None for summary in summaries):
        return None
    # Explicitly state that separate package maxima are not a compatible set.
    candidate = ("Registry version observations (not compatibility or pin changes):\n"
                 + "\n".join(summaries))
    if len(candidate.encode("utf-8")) >= len(stdout.encode("utf-8")):
        return None
    return {
        "output": candidate, "family": "registry_versions", "changed": True,
        "omitted_lines": max(0, len(stdout.splitlines()) - len(candidate.splitlines())),
        "raw_sha256": hashlib.sha256(stdout.encode("utf-8")).hexdigest(),
    }
