"""Shell wire framing: map an untrusted script to the governed process runner."""
from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
from typing import Any, Sequence

from kitt.domain.maven import is_maven_validation

from kitt_protocol import MAX_TOOL_ARGUMENT_BYTES


@dataclass(frozen=True)
class Dialect:
    version: str = "kitt-shell/v3"
    max_input_bytes: int = MAX_TOOL_ARGUMENT_BYTES


SPEC = Dialect()


class ShellFacadeError(ValueError):
    def __init__(self, message: str, *, category: str = "dialect_error"):
        super().__init__(message)
        self.category = category


@dataclass(frozen=True)
class ShellAction:
    command: str
    operation: str
    arguments: dict[str, Any]
    line_numbers: bool = False


def parse_shell_action(raw: str) -> ShellAction:
    if not isinstance(raw, str) or not raw.strip():
        raise ShellFacadeError("one shell script is required", category="invalid_action")
    try:
        encoded = raw.encode("utf-8")
    except UnicodeEncodeError:
        raise ShellFacadeError("action must be valid UTF-8", category="encoding") from None
    if b"\x00" in encoded:
        raise ShellFacadeError("shell scripts cannot contain NUL bytes", category="encoding")
    # Exact operator-shaped aliases enter the governed runtime directly.
    # No prefix match, interpolation or command parsing grants an alias.
    literal = raw.split()
    if raw.strip() == "repo.list":
        return ShellAction("repo.list", "repo.list", {})
    if "\n" not in raw and "\r" not in raw and literal and literal[0] in {
        "project.build", "project.test", "project.probe_env",
    }:
        if len(literal) == 1:
            return ShellAction(literal[0], literal[0], {})
        if (len(literal) == 2 and literal[0] != "project.probe_env"
                and literal[1] in {"maven", "gradle", "cargo", "node"}):
            return ShellAction(literal[0], literal[0], {"toolchain": literal[1]})
    arguments = {"argv": ["sh", "-c", raw], "shell_session": True}
    envelope = {"operation": "process.run", "arguments": arguments}
    if (len(encoded) > SPEC.max_input_bytes or
            len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_TOOL_ARGUMENT_BYTES):
        raise ShellFacadeError("action exceeds the byte limit", category="byte_limit")
    return ShellAction("sh", "process.run", arguments)


def shell_contract(*, compact: bool = False, network: bool = False) -> str:
    online = ("Install dependencies locally, noninteractively, without sudo. "
              "For missing Node CLIs use npm exec --yes --package <pkg>@<version> -- <cli> or the local prefix.")
    discovery = "Skip .kitt/ and .kitt-router.json unless user asks."
    if compact:
        return (
            'Return one JSON object with keys type and content. For an action, set type to shell '
            'and content to the complete executable POSIX command, including real file paths. '
            'Use relative workspace paths; cwd/variables/functions persist. Respect sandbox/permissions. '
            'Read missing source; ' + discovery + ' Edit real files. '
            'Run install/build/test alone; no pipes or echoes. '
            + (online + ' Never' if network else 'Request approved dependency provisioning and verify offline; never')
            + ' fake artifacts, downgrade versions or skip tests. '
            'Set type to final only after the host confirms the requested work, or to report an actual blocker. '
            'Put the truthful result in content. Escape quotes and newlines.'
        )
    return (
        'Return exactly one JSON object {"type":"shell","content":"script"} '
        'to execute a Unix POSIX shell script with sh -c in the workspace. '
        "Pipes, expansions, redirections and multiline scripts are supported. "
        "Start at workspace root; use relative paths, not /workspace. Cwd, variables and functions persist. "
        "Respect sandbox/permissions. "
        + discovery + " "
        "Reuse files already in context. "
        "Verify evidence paths/ranges; inferred calls are hints. "
        "Batch small related reads into one shell script (use targeted sed -n A,Bp ranges for larger files), "
        "edit and verify in few actions. "
        "Install/build/test alone: output pipelines can hide failure status. Missing dependencies are "
        "environment blockers. "
        + (online if network else "Request approved provisioning and rerun offline.")
        + " Never fabricate, copy or rename "
        "artifacts, downgrade versions or skip tests to pass. Use standalone mvn or ./mvnw for the workspace cache. "
        'When finished, return {"type":"final","content":"summary"}. '
        'Escape newlines and quotes in JSON strings.'
    )


def shell_reference() -> str:
    return 'Send {"type":"shell","content":"script"}; scripts run via `sh -c` through `process.run`.'


def shell_has_pipeline(script: str) -> bool:
    """Detect a shell pipeline without treating quoted pipes or || as pipes."""
    if "|" not in script:
        return False
    # Substitutions may contain nested shell syntax, including inside quotes.
    if "$(" in script or "`" in script:
        return True
    quote = ""
    escaped = False
    comment = False
    index = 0
    while index < len(script):
        char = script[index]
        if comment:
            if char == "\n":
                comment = False
        elif escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "#" and (index == 0 or script[index - 1].isspace()):
            comment = True
        elif char == "|":
            if index + 1 < len(script) and script[index + 1] == "|":
                index += 1
            else:
                return True
        index += 1
    return False


def format_shell_output(action: ShellAction, output: str, metadata: dict[str, Any]) -> str:
    return output


def shell_grammar(*, required_type: str | None = None) -> str:
    # Shell parsing belongs to sh; the grammar describes only the JSON envelope.
    grammar = (
        'root ::= "{" ws "\\"type\\"" ws ":" ws ("\\"shell\\"" | "\\"final\\"") '
        'ws "," ws "\\"content\\"" ws ":" ws string ws "}" ws\n'
        'ws ::= [ \\t\\n\\r]*\n'
        'string ::= "\\"" ([^"\\\\\\x00-\\x1f] | "\\\\" '
        '(["\\\\/bfnrt] | "u" [0-9a-fA-F] [0-9a-fA-F] [0-9a-fA-F] [0-9a-fA-F]))* "\\""\n'
    )

    if required_type in ("shell", "replace"):
        # The host selects a single action type for one corrective round.
        grammar = grammar.replace(r'("\"shell\"" | "\"final\"")', r'"\"' + required_type + r'\""')
    elif required_type is not None:
        raise ValueError("Unknown required shell response type")
    return grammar


def parse_shell_response(raw: str, *, reject_placeholders: bool = False) -> ShellAction | str:
    if not isinstance(raw, str) or len(raw) > SPEC.max_input_bytes:
        raise ShellFacadeError("response must be bounded UTF-8 text", category="byte_limit")
    try:
        if len(raw.encode("utf-8")) > SPEC.max_input_bytes:
            raise ShellFacadeError("response exceeds the byte limit", category="byte_limit")
        def object_pairs(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate key")
                result[key] = value
            return result
        envelope = json.loads(raw, object_pairs_hook=object_pairs)
        if (not isinstance(envelope, dict) or set(envelope) != {"type", "content"}
                or envelope["type"] not in ("shell", "final")
                or not isinstance(envelope["content"], str)):
            raise ValueError("invalid envelope")
        content = envelope["content"]
        content.encode("utf-8")
        if envelope["type"] == "final":
            return content
        if reject_placeholders and content.strip() in {"script", "command", "...", "<POSIX sh script>"}:
            # Legacy instruction examples can survive in stored skills/history.
            # Never execute their bare placeholder as a requested file edit.
            raise ShellFacadeError("a bare placeholder is not a workspace edit; supply a complete command",
                                   category="placeholder_action")
        return parse_shell_action(content)
    except ShellFacadeError:
        raise
    except (UnicodeEncodeError, json.JSONDecodeError, RecursionError, ValueError):
        raise ShellFacadeError("response requires a valid shell or final JSON envelope", category="invalid_action") from None


def shell_envelope_schema(*, required_type: str | None = None) -> dict[str, Any]:
    """Return the JSON Schema equivalent of the selected shell grammar."""
    if required_type not in (None, "shell", "replace"):
        raise ValueError("Unknown required shell response type")
    return {
        "type": "object",
        "properties": {
            "type": {"type": "string", "enum": [required_type] if required_type else ["shell", "final"]},
            "content": {"type": "string"},
        },
        "required": ["type", "content"],
        "additionalProperties": False,
    }


def shell_wire_supported(profile: Any) -> bool:
    """Return whether ``profile`` can enforce the shell/final envelope."""
    if profile is None:
        return False
    backend = str(getattr(profile, "backend", "") or "").strip().lower()
    protocol = str(getattr(profile, "protocol", "") or "").strip().lower()
    if "proxy" in backend or "proxy" in protocol:
        return False
    if backend in {"anthropic", "gemini", "google"} or protocol in {
        "anthropic-messages", "gemini-generate-content",
    }:
        return False
    if backend == "ollama" or protocol == "ollama-chat":
        return True
    return bool(
        getattr(profile, "supports_grammar", False)
        or getattr(profile, "supports_json", False)
    )


def shell_wire_enabled(profile: Any) -> bool:
    """Return whether shell-first framing is active for ``profile``."""
    return getattr(profile, "wire_format", None) == "shell" and shell_wire_supported(profile)


def rescue_shell_read(raw: str) -> ShellAction | None:
    return None


_READONLY_SHELL_CMDS = frozenset({
    "ls", "find", "cat", "head", "tail", "nl", "wc", "grep", "egrep", "fgrep",
    "rg", "awk", "cut", "sort", "uniq", "pwd", "tree", "stat", "file",
    "printf", "echo", "true", "sed", "git", "which", "whereis", "uname", "df",
})
_READONLY_GIT_SUBCMDS = frozenset({
    "status", "diff", "log", "show", "rev-parse", "--version", "branch",
})
_FIND_FORBIDDEN_FLAGS = frozenset({
    "-exec", "-execdir", "-ok", "-okdir", "-delete",
    "-fprint", "-fprint0", "-fprintf", "-fls",
})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SED_PRINT_EXPR_RE = re.compile(
    r"^(?:(?:\d+|\$)(?:,(?:\d+|\$))?p(?:\s*;\s*(?:\d+|\$)(?:,(?:\d+|\$))?p)*|/[^/\r\n;]+/p)$"
)
_AWK_FORBIDDEN_RE = re.compile(r"(?i)\b(system|getline|close)\b|[>|]")


_VERSION_PROBE_NAMES = frozenset({
    "java", "javac", "mvn", "mvnw", "gradle", "gradlew", "node", "npm",
    "pnpm", "yarn", "python", "python3", "cargo", "rustc", "go", "dotnet",
})


def is_version_or_local_port_probe(argv: Sequence[str]) -> bool:
    """Classify observations for pacing only; never use as authority."""
    if not argv:
        return False
    name = argv[0].rsplit("/", 1)[-1].casefold().removesuffix(".exe")
    args = list(argv[1:])
    if name in _VERSION_PROBE_NAMES:
        return args in (["-version"], ["--version"], ["-V"], ["-v"]) or (
            name == "go" and args == ["version"]
        )
    if name != "pg_isready":
        return False
    if all(arg in {"-q", "--quiet"} for arg in args):
        return True
    # A known local service probe with a numeric port, not a generic scanner.
    filtered = [arg for arg in args if arg not in {"-q", "--quiet"}]
    return len(filtered) == 4 and filtered[0] == "-h" and filtered[1] in {
        "127.0.0.1", "::1", "localhost",
    } and filtered[2] == "-p" and filtered[3].isdigit()


def _is_safe_readonly_segment(tokens: list[str], *, environment_probes: bool = False) -> bool:
    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    args = tokens[idx:]
    if not args:
        return False
    cmd = args[0].rsplit("/", 1)[-1]
    if cmd not in _READONLY_SHELL_CMDS:
        return environment_probes and idx == 0 and is_version_or_local_port_probe(args)

    if cmd == "find":
        return not any(arg in _FIND_FORBIDDEN_FLAGS for arg in args[1:])

    if cmd == "sort":
        return not any(arg == "-o" or arg.startswith("--output") for arg in args[1:])

    if cmd == "rg":
        return not any(arg == "--pre" or arg.startswith("--pre=") for arg in args[1:])

    if cmd == "awk":
        for arg in args[1:]:
            if (
                arg in {"-i", "--include", "-f", "--file"}
                or arg.startswith(("-i", "--include=", "-f", "--file="))
                or _AWK_FORBIDDEN_RE.search(arg)
            ):
                return False
        return True

    if cmd == "git":
        if len(args) < 2 or args[1] not in _READONLY_GIT_SUBCMDS:
            return False
        if any(
            arg == "--output" or arg.startswith("--output=") or arg == "--ext-diff"
            for arg in args[2:]
        ):
            return False
        if args[1] == "branch":
            bad = {"-d", "-D", "-m", "-M", "-c", "-C", "-f", "--delete", "--move", "--copy", "--force"}
            return not any(arg in bad or arg.startswith("--edit-description") for arg in args[2:])
        return True

    if cmd == "sed":
        quiet = False
        expressions: list[str] = []
        positionals: list[str] = []
        i = 1
        while i < len(args):
            arg = args[i]
            if arg in {"-n", "--quiet", "--silent"}:
                quiet = True
            elif arg in {"-E", "-r", "-u", "--posix"}:
                pass
            elif arg == "-e":
                i += 1
                if i >= len(args):
                    return False
                expressions.append(args[i])
            elif arg.startswith("-e") and len(arg) > 2:
                expressions.append(arg[2:])
            elif arg.startswith("-"):
                return False
            else:
                positionals.append(arg)
            i += 1
        if not quiet:
            return False
        if not expressions:
            if not positionals:
                return False
            expressions.append(positionals.pop(0))
        return all(_SED_PRINT_EXPR_RE.match(expr.strip()) for expr in expressions)

    return True


def is_readonly_shell_script(script: str, *, for_progress: bool = False) -> bool:
    """Recognize read-only scripts; cosmetic output redirects count only for progress."""
    return (readonly_shell_progress_key(script) is not None if for_progress
            else _readonly_shell_tokens(script, for_progress=False) is not None)


def readonly_shell_progress_key(script: str, *, include_registry: bool = True) -> tuple[str, ...] | None:
    """Reuse the classifier's tokens without collapsing spaces inside arguments."""
    if include_registry:
        from kitt.domain.registry_observation import registry_progress_key
        if registry_key := registry_progress_key(("sh", "-c", script)):
            return registry_key
    return _readonly_shell_tokens(script, for_progress=True)


def is_environment_discovery_script(script: str) -> bool:
    from kitt.domain.registry_observation import registry_progress_key
    return (registry_progress_key(("sh", "-c", script)) is not None
            or _readonly_shell_tokens(script, for_progress=True, environment_probes=True) is not None)


def _readonly_shell_tokens(
    script: str, *, for_progress: bool, environment_probes: bool = False,
) -> tuple[str, ...] | None:
    if not isinstance(script, str) or not script.strip() or len(script) > 8192 or "\x00" in script:
        return None
    try:
        lex = shlex.shlex(script, posix=True, punctuation_chars=True)
        lex.whitespace = " \t\r"
        lex.whitespace_split = False
        tokens = list(lex)
    except ValueError:
        return None
    if not tokens:
        return None

    if for_progress:
        # These output redirects convey no workspace progress. Do not relax
        # the classifier used for workspace/evidence policy.
        filtered = []
        index = 0
        while index < len(tokens):
            if tokens[index:index + 3] in (["2", ">&", "1"], ["2", ">", "/dev/null"]):
                index += 3
            else:
                filtered.append(tokens[index])
                index += 1
        tokens = filtered

    segments: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if "$(" in tok or "`" in tok:
            return None
        if tok in {";", "&&", "||", "|", "\n"}:
            if current:
                segments.append(current)
                current = []
            elif tok in {"&&", "||", "|"}:
                return None
            continue
        if tok in {"(", ")", "{", "}"} or (tok and tok[0] in "&<>"):
            return None
        current.append(tok)
    if current:
        segments.append(current)
    return tuple(tokens) if segments and all(_is_safe_readonly_segment(seg, environment_probes=environment_probes) for seg in segments) else None


_VALIDATION_COMMAND_RE = re.compile(
    r"(?:^|\s)(?:"
    r"(?:\./)?gradlew?\s+(?:test|check|build)|"
    r"npm\s+(?:test|run\s+(?:test|build|check|lint))|"
    r"pnpm\s+(?:test|run\s+(?:test|build|check|lint)|build)|"
    r"yarn\s+(?:test|build|lint)|"
    r"(?:npx\s+)?ng\s+(?:test|build)|"
    r"pytest(?:\s|$)|python(?:3)?\s+-m\s+pytest|"
    r"go\s+test(?:\s|$)|cargo\s+(?:test|check|build)|dotnet\s+(?:test|build)"
    r")",
    re.IGNORECASE,
)


def shell_command_script(argv: Sequence[str]) -> str | None:
    if (
        len(argv) == 3
        and argv[0].replace("\\", "/").rsplit("/", 1)[-1] in {"sh", "bash", "dash", "zsh"}
        and argv[1] in {"-c", "-lc"}
    ):
        return argv[2]
    return None


def _validation_executable(argv: Sequence[str]) -> bool:
    if not argv:
        return False
    head = argv[0].replace("\\", "/").rsplit("/", 1)[-1]
    return is_maven_validation(argv) or bool(
        _VALIDATION_COMMAND_RE.match(" ".join([head, *argv[1:]]))
    )


def _contains_command(argv: Sequence[str], predicate) -> bool:
    script = shell_command_script(argv)
    if script is None:
        return predicate(argv)
    try:
        lexer = shlex.shlex(script.strip(), posix=True, punctuation_chars=True)
        lexer.whitespace = " \t\r"
        lexer.wordchars += "=+@%,"
        lexer.whitespace_split = False
        tokens = list(lexer)
    except ValueError:
        return False
    if any(token in {"<<", "<<-", "<<<"} for token in tokens):
        # Here-doc bodies are data, not evidence of an executed test.
        return False
    segment: list[str] = []
    for token in [*tokens, ";"]:
        if token in {"\n", ";", ";;", "&&", "||", "&", "|", "(", ")", "{", "}"}:
            if predicate(segment):
                return True
            segment = []
        elif segment or (token not in {"!", "command", "exec", "time"} and not _ENV_ASSIGN_RE.match(token)):
            segment.append(token)
    return False



def is_validation_process(argv: Sequence[str]) -> bool:
    return _contains_command(argv, _validation_executable)


# Package managers and generators can report success only when their own
# exit status is observed, just like build/test executables. Keep this
# distinct from validation: installing dependencies is not a passing test.
_DEPENDENCY_COMMAND_RE = re.compile(
    r"^(?:npm|pnpm|yarn|bun)\s+(?:-[^\s]+\s+)*(?:install|i|ci|add|update|upgrade|remove|uninstall|exec|dlx|create|init)(?:\s|$)"
    r"|^npx(?:\s|$)"
    r"|^cargo\s+(?:install|fetch|update)(?:\s|$)"
    r"|^go\s+(?:get|install|build|vet|mod\s+(?:download|tidy))(?:\s|$)"
    r"|^(?:pip3?|python3?\s+-m\s+pip)\s+(?:install|download|wheel|uninstall)(?:\s|$)"
    r"|^uv\s+(?:sync|run|pip\s+install|tool\s+install)(?:\s|$)"
    r"|^dotnet\s+(?:restore|tool\s+(?:install|update))(?:\s|$)"
    r"|^(?:composer|bundle)\s+(?:install|update|require)(?:\s|$)"
    r"|^mvnw?\s+(?:-[^\s]+\s+)*(?:dependency:[^\s]+|[^\s]+:go-offline)(?:\s|$)",
    re.IGNORECASE,
)


def _dependency_executable(argv: Sequence[str]) -> bool:
    if not argv:
        return False
    head = argv[0].replace("\\", "/").rsplit("/", 1)[-1]
    return bool(_DEPENDENCY_COMMAND_RE.match(" ".join([head, *argv[1:]])))


def unconfirmed_command_status(argv: Sequence[str]) -> tuple[str, str] | None:
    """Status evidence only; never rewrite commands or infer exit codes from text."""
    if not validation_status_is_ambiguous(argv):
        return None
    if is_validation_process(argv):
        return (
            "VALIDATION_STATUS_UNCONFIRMED",
            "The shell exited with code 0, but this command can mask build/test failures. "
            "Run the validation command alone to record its actual exit status.",
        )
    if _contains_command(argv, _dependency_executable):
        return (
            "TOOLCHAIN_STATUS_UNCONFIRMED",
            "The shell exited with code 0, but a package/build command's own exit status is unknown. "
            "Run that command alone, without output pipelines or status echoes.",
        )
    return None


def validation_status_is_ambiguous(argv: Sequence[str]) -> bool:
    """Reject shell statuses that can mask a failed build/test, not only pipes."""
    script = shell_command_script(argv)
    if script is None:
        return is_maven_validation(argv) and any(arg in {"-fn", "--fail-never"} for arg in argv)
    try:
        lexer = shlex.shlex(script.strip(), posix=True, punctuation_chars=True)
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = False
        tokens = list(lexer)
    except ValueError:
        return True
    if any(char in script.strip() for char in ("\n", "\r", "`", "$(")):
        return True
    for token in tokens:
        if token in {";", ";;", "|", "||", "&&", "&", "(", ")", "{", "}", "!", "if", "for", "while",
                     "until", "case", "trap", "eval", "return", "exit", "-fn", "--fail-never"}:
            return True
        if token == "\n":
            return True
    return False
