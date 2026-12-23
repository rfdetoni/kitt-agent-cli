"""Registry metadata observations, strictly for progress accounting.

Nothing in this module authorizes a command, approves network access, validates
an install or permits bundled actions. Even metadata commands may write caches.
"""
from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
from typing import Sequence

_PACKAGE = re.compile(r"(?:@[a-zA-Z0-9._-]+/)?[a-zA-Z0-9][a-zA-Z0-9._-]{0,199}")
_NPM_SPEC = re.compile(r"(?:[~^]?[0-9]+(?:\.[0-9]+){0,2}(?:-[a-zA-Z0-9.-]+)?|[a-zA-Z][a-zA-Z0-9._-]{0,49})")
_EXACT_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.-]+)?")
_FIELD = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]{0,63}")
_MODULE = re.compile(r"[a-zA-Z0-9.-]+(?:/[a-zA-Z0-9._-]+)+")
_NPM_NO_MATCH = re.compile(r"(?im)^\s*npm (?:error|ERR!) 404 No match found for version ([^\s]+)\s*$")
_NPM_E404 = re.compile(r"(?im)^\s*npm (?:error|ERR!) code E404\s*$")
_NPM_RESOURCE = re.compile(r"""(?im)^\s*npm (?:error|ERR!) 404\s+The requested resource ['"]([^'"]+)['"] could not be found(?: or you do not have permission to access it)?\.?\s*$""")


@dataclass(frozen=True)
class RegistryQuery:
    family: str
    package: str
    version: str
    fields: tuple[str, ...]

    @property
    def key(self) -> str:
        return json.dumps((self.family, self.package, self.version, self.fields), separators=(",", ":"))


def _npm_spec(value: str) -> tuple[str, str] | None:
    split = value.rsplit("@", 1) if "@" in value[1:] else [value]
    package, version = split[0], split[1] if len(split) == 2 else ""
    return (package, version) if _PACKAGE.fullmatch(package) and (not version or _NPM_SPEC.fullmatch(version)) else None


def _query(args: Sequence[str]) -> RegistryQuery | None:
    if not args or len(args) > 16 or not all(isinstance(arg, str) and 0 < len(arg) <= 256 for arg in args):
        return None
    if args[0] == "npm" and len(args) >= 3 and args[1] in {"view", "info", "show"}:
        spec = _npm_spec(args[2])
        options = tuple(args[3:])
        if spec and all(_FIELD.fullmatch(arg) or arg in {"--json", "--registry=https://registry.npmjs.org"} for arg in options):
            return RegistryQuery("npm", *spec, options)
    if args[:3] == ("pip", "index", "versions") or args[:3] == ("pip3", "index", "versions"):
        args = args[3:]
        if args and _PACKAGE.fullmatch(args[0]) and not args[0].startswith("@") and all(arg == "--pre" for arg in args[1:]):
            return RegistryQuery("pip", args[0].lower(), "", tuple(args[1:]))
    if args[:2] in {("python", "-m"), ("python3", "-m")} and args[2:5] == ("pip", "index", "versions"):
        return _query(("pip", *args[3:]))
    if args[:2] in {("cargo", "search"), ("cargo", "info")} and len(args) >= 3:
        spec = _npm_spec(args[2])
        options = args[3:]
        if spec and not spec[0].startswith("@") and (
            not options or (args[1] == "search" and len(options) == 2 and options[0] == "--limit"
                            and options[1].isdigit() and 1 <= int(options[1]) <= 100)
        ):
            return RegistryQuery("cargo", *spec, (args[1], *options))
    if args[:3] == ("go", "list", "-m") and len(args) == 5 and args[3] == "-versions" and _MODULE.fullmatch(args[4]):
        return RegistryQuery("go", args[4], "", ("versions",))
    return None


def registry_queries(
    argv: Sequence[str], *, progress_only: bool = False,
) -> tuple[RegistryQuery, ...] | None:
    """Recognize literal metadata queries and bounded display-only shell syntax."""
    if not isinstance(argv, (tuple, list)) or not argv or not all(isinstance(arg, str) for arg in argv):
        return None
    args = tuple(argv)
    if len(args) != 3 or args[:2] != ("sh", "-c"):
        query = _query(args)
        return (query,) if query else None
    script = args[2]
    if not script or len(script) > 8192 or any(char in script for char in ("$", "`", "\x00", "\\", "*", "?")):
        return None
    try:
        lexer = shlex.shlex(script, posix=True, punctuation_chars="();<>|&\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None
    # Cosmetic stderr redirects can be removed only for progress identity.
    filtered = []
    pos = 0
    while pos < len(tokens):
        if tokens[pos:pos + 3] in (["2", ">&", "1"], ["2", ">", "/dev/null"]):
            pos += 3
        else:
            filtered.append(tokens[pos])
            pos += 1
    queries = []
    segment = []
    previous = ";"
    for tok in [*filtered, *([] if filtered and filtered[-1] in {";", "\n"} else [";"])]:
        if tok in {";", "&&", "\n", "|"} or (progress_only and tok == "||"):
            if not segment:
                return None
            parts = tuple(segment)
            query = _query(parts)
            if previous == "|":
                # Only head/tail with a bounded literal line count.
                if not re.fullmatch(r"(?:head|tail) (?:-[0-9]{1,3}|-n [0-9]{1,3})", " ".join(parts)) or tok == "|":
                    return None
            elif query is not None:
                queries.append(query)
            elif progress_only and previous == "||" and parts == ("true",) and tok != "|":
                queries.append(RegistryQuery("shell", "true", "", ()))
            elif progress_only and tok != "|" and (
                (len(parts) == 2 and parts[0] in {"node", "npm", "npx", "python", "python3", "pip", "pip3", "cargo", "go"}
                 and parts[1] in {"-v", "--version"})
                or (parts[0] == "which" and 2 <= len(parts) <= 8 and all(
                    tool in {"node", "npm", "npx", "python", "python3", "pip", "pip3", "cargo", "go", "mvn"}
                    for tool in parts[1:]))
            ):
                queries.append(RegistryQuery("environment", parts[0], "", parts[1:]))
            elif (parts[0] == "echo" and len(parts) == 2 and re.fullmatch(r"-{2,12}", parts[1]) and tok != "|"):
                pass
            else:
                return None
            if tok == "||":
                # Conditional fallback is observable but not interchangeable
                # with sequential queries, nor is it complete version evidence.
                queries.append(RegistryQuery("shell", "fallback", "", ()))
            previous, segment = tok, []
        else:
            if tok.startswith((">", "<", "&")) or tok in {"(", ")", "{", "}"}:
                return None
            segment.append(tok)
    return (tuple(queries) if 0 < len(queries) <= (24 if progress_only else 16)
            and any(query.family in {"npm", "pip", "cargo", "go"} for query in queries) else None)


def registry_progress_key(argv: Sequence[str]) -> tuple[str, ...] | None:
    queries = registry_queries(argv, progress_only=True)
    return ("registry", *(query.key for query in queries)) if queries else None


def missing_npm_version(argv: Sequence[str], output: object) -> RegistryQuery | None:
    """Match the npm exact-version diagnostic to the actual requested package."""
    queries = registry_queries(argv)
    if not queries:
        return None
    if isinstance(output, str) and len(output) <= 65536:
        try:
            output = json.loads(output)
        except ValueError:
            return None
    if not isinstance(output, dict) or type(output.get("returncode")) is not int or output["returncode"] == 0:
        return None
    text = "\n".join(str(output.get(stream) or "") for stream in ("stdout", "stderr"))
    if len(text) > 65536 or not _NPM_E404.search(text):
        return None
    versions = set(_NPM_NO_MATCH.findall(text))
    resources = set(_NPM_RESOURCE.findall(text))
    matched = [query for query in queries
               if query.family == "npm" and _EXACT_VERSION.fullmatch(query.version)
               and query.version in versions and f"{query.package}@{query.version}" in resources]
    return matched[0] if len(matched) == 1 else None


def observed_npm_version_query(argv: Sequence[str], output: object) -> RegistryQuery | None:
    """A single successful actual version response can invalidate a negative guess streak."""
    queries = registry_queries(argv)
    if not queries or len(queries) != 1:
        return None
    query = queries[0]
    if query.family != "npm" or not {"version", "versions"}.intersection(query.fields):
        return None
    if isinstance(output, str) and len(output) <= 65536:
        try:
            output = json.loads(output)
        except ValueError:
            return None
    if not isinstance(output, dict) or type(output.get("returncode")) is not int or output["returncode"] != 0:
        return None
    stdout = output.get("stdout")
    if not isinstance(stdout, str) or len(stdout) > 65536 or not re.search(r"\b[0-9]+\.[0-9]+\.[0-9]+\b", stdout):
        return None
    return query
