"""Closed virtual Unix dialect: pure parsing and mapping, never execution."""
from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

from kitt_protocol import MAX_TOOL_ARGUMENT_BYTES

DIALECT_VERSION = "kitt-shell/v1"


@dataclass(frozen=True)
class Flag:
    name: str
    target: str
    kind: str = "switch"
    value: Any = True
    required: bool = False


@dataclass(frozen=True)
class Operand:
    target: str
    kind: str = "path"
    default: str | None = None


@dataclass(frozen=True)
class Command:
    name: str
    operation: str
    operands: tuple[Operand, ...]
    flags: tuple[Flag, ...] = ()
    arguments: tuple[tuple[str, Any], ...] = ()
    flags_after_operands: bool = False


@dataclass(frozen=True)
class WriteForm:
    command: str = "cat"
    operation: str = "repo.write_file"
    marker: str = "EOF"

    @property
    def prefix(self) -> str:
        return f"{self.command} > "

    @property
    def suffix(self) -> str:
        return f" <<'{self.marker}'"


@dataclass(frozen=True)
class Dialect:
    version: str
    commands: tuple[Command, ...]
    max_input_bytes: int = MAX_TOOL_ARGUMENT_BYTES
    max_words: int = 16
    max_path_bytes: int = 4096
    max_pattern_chars: int = 256
    max_lines: int = 5000
    max_output_tokens: int = 800
    max_results: int = 100
    max_depth: int = 32
    final_prefix: str = "final_response "
    write: WriteForm = WriteForm()


SPEC = Dialect(DIALECT_VERSION, (
    Command("ls", "repo.list", (Operand("path", default="."),)),
    Command("cat", "repo.read", (Operand("path"),), (Flag("-n", "line_numbers"),),
            (("line_mode", "lf"), ("limit_lines", 100))),
    Command("head", "repo.read", (Operand("path"),), (Flag("-n", "limit_lines", "integer"),),
            (("line_mode", "lf"), ("limit_lines", 10))),
    Command("tail", "repo.read", (Operand("path"),), (Flag("-n", "tail_lines", "integer"),),
            (("line_mode", "lf"), ("tail_lines", 10))),
    Command("grep", "repo.search", (Operand("query", "pattern"), Operand("path")),
            (Flag("-n", "line_numbers"), Flag("-i", "case_sensitive", value=False),
             Flag("-r", "recursive")),
            (("regex", False), ("case_sensitive", True), ("recursive", False),
             ("view", "matches"), ("context_lines", 0))),
    Command("find", "repo.list", (Operand("path"),),
            (Flag("-name", "name_pattern", "pattern"), Flag("-type", "entry_type", "type")),
            (("recursive", True), ("include_root", True)), flags_after_operands=True),
    Command("sed", "repo.read", (Operand("range", "range"), Operand("path")),
            (Flag("-n", "quiet", required=True),), (("line_mode", "lf"),)),
    Command("wc", "repo.read", (Operand("path"),),
            (Flag("-l", "count_lines", required=True),)),
))


class ShellFacadeError(ValueError):
    """A bounded deterministic dialect rejection, never a fallback request."""

    def __init__(self, message: str, *, category: str = "dialect_error"):
        super().__init__(message)
        self.category = category


@dataclass(frozen=True)
class ShellAction:
    command: str
    operation: str
    arguments: dict[str, Any]
    line_numbers: bool = False


def _words(raw: str) -> list[str]:
    if not isinstance(raw, str) or len(raw) > SPEC.max_input_bytes:
        raise ShellFacadeError("action must be bounded UTF-8 text", category="byte_limit")
    try:
        if len(raw.encode("utf-8")) > SPEC.max_input_bytes:
            raise ShellFacadeError("action exceeds the byte limit", category="byte_limit")
    except UnicodeEncodeError:
        raise ShellFacadeError("action must be valid UTF-8", category="encoding") from None
    line = raw[:-2] if raw.endswith("\r\n") else raw.removesuffix("\n")
    if any(character in line for character in ";&|$`<>\\"):
        raise ShellFacadeError("shell operators, escapes and expansions are forbidden", category="syntax_injection")
    if any(ord(character) < 32 and character != "\t" or ord(character) == 127 for character in line):
        raise ShellFacadeError("only one command line is allowed", category="syntax_injection")
    quote = ""
    for character in line:
        if character in "\"'":
            if not quote:
                quote = character
            elif quote == character:
                quote = ""
        elif not quote and character in "*?[]~":
            raise ShellFacadeError("expansion is forbidden; quote literal patterns", category="syntax_injection")
    try:
        lexer = shlex.shlex(line, posix=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        words = []
        for word in lexer:
            words.append(word)
            if len(words) > SPEC.max_words:
                raise ShellFacadeError("too many command words", category="byte_limit")
    except ValueError as exc:
        if isinstance(exc, ShellFacadeError):
            raise
        raise ShellFacadeError("unclosed command quote", category="syntax_injection") from None
    if not words:
        raise ShellFacadeError("one command is required", category="unknown_command")
    return words


def _value(kind: str, value: str) -> Any:
    if kind == "path":
        path = PurePosixPath(value)
        if (not value or len(value.encode("utf-8")) > SPEC.max_path_bytes
                or path.is_absolute() or PureWindowsPath(value).drive or ".." in path.parts):
            raise ShellFacadeError("path must be workspace-relative without parent traversal", category="invalid_operand")
        return path.as_posix()
    if kind == "integer":
        if not re.fullmatch(r"[0-9]{1,4}", value) or int(value) > SPEC.max_lines:
            raise ShellFacadeError(f"line count must be between 0 and {SPEC.max_lines}", category="invalid_operand")
        return int(value)
    if kind == "range":
        match = re.fullmatch(r"([1-9][0-9]{0,8}),([1-9][0-9]{0,8})p", value)
        if not match:
            raise ShellFacadeError("sed requires -n 'X,Yp' with positive inclusive lines", category="invalid_operand")
        start, end = map(int, match.groups())
        if end < start or end - start + 1 > SPEC.max_lines:
            raise ShellFacadeError(f"sed range must be ordered and at most {SPEC.max_lines} lines", category="invalid_operand")
        return {"start_line": start, "end_line": end}
    if kind == "type":
        if value not in {"f", "d"}:
            raise ShellFacadeError("find -type allows only f or d", category="invalid_operand")
        return {"f": "file", "d": "directory"}[value]
    if not value or len(value) > SPEC.max_pattern_chars:
        raise ShellFacadeError(f"pattern must contain 1 to {SPEC.max_pattern_chars} characters", category="invalid_operand")
    return value


def parse_shell_action(raw: str) -> ShellAction:
    """Translate one untrusted action; the normal runtime still owns authority."""
    if isinstance(raw, str) and raw.startswith(SPEC.write.prefix):
        return _parse_write(raw)
    words = _words(raw)
    command = next((item for item in SPEC.commands if item.name == words[0]), None)
    if command is None:
        allowed = " ".join(item.name for item in SPEC.commands)
        raise ShellFacadeError(f"unknown command; allowed: {allowed}", category="unknown_command")
    flags = {flag.name: flag for flag in command.flags}
    arguments = dict(command.arguments)
    operands: list[str] = []
    seen: set[str] = set()
    cursor = 1
    while cursor < len(words):
        word = words[cursor]
        cursor += 1
        if not word.startswith("-"):
            operands.append(word)
            continue
        flag = flags.get(word)
        if flag is None:
            allowed = " ".join(flags) or "none"
            printable = word[:48]
            raise ShellFacadeError(f"unknown flag {printable} for {command.name}; allowed: {allowed}", category="invalid_flag")
        if word in seen:
            raise ShellFacadeError(f"duplicate flag {word} for {command.name}", category="invalid_flag")
        seen.add(word)
        if flag.kind == "switch":
            arguments[flag.target] = flag.value
        else:
            if cursor >= len(words):
                raise ShellFacadeError(f"flag {word} requires a value", category="invalid_flag")
            arguments[flag.target] = _value(flag.kind, words[cursor])
            cursor += 1
    for flag in command.flags:
        if flag.required and flag.name not in seen:
            raise ShellFacadeError(f"{command.name} requires {flag.name}", category="invalid_flag")
    required = sum(operand.default is None for operand in command.operands)
    if not required <= len(operands) <= len(command.operands):
        raise ShellFacadeError(f"{command.name} requires {required} to {len(command.operands)} operands", category="invalid_operand")
    for index, operand in enumerate(command.operands):
        value = _value(operand.kind, operands[index] if index < len(operands) else operand.default)
        if operand.kind == "range":
            arguments.update(value)
        else:
            arguments[operand.target] = value
    line_numbers = arguments.pop("line_numbers", False)
    arguments.pop("quiet", None)
    arguments["max_tokens"] = SPEC.max_output_tokens
    if command.operation in {"repo.list", "repo.search"}:
        arguments["limit" if command.operation == "repo.list" else "max_results"] = SPEC.max_results
    if arguments.get("recursive"):
        arguments["depth"] = SPEC.max_depth
    if len(json.dumps(arguments, ensure_ascii=False).encode("utf-8")) > MAX_TOOL_ARGUMENT_BYTES:
        raise ShellFacadeError("mapped arguments exceed the protocol byte limit", category="byte_limit")
    return ShellAction(command.name, command.operation, arguments, line_numbers)


def _parse_write(raw: str) -> ShellAction:
    try:
        if len(raw) > SPEC.max_input_bytes or len(raw.encode("utf-8")) > SPEC.max_input_bytes:
            raise ShellFacadeError("action exceeds the byte limit", category="byte_limit")
    except UnicodeEncodeError:
        raise ShellFacadeError("action must be valid UTF-8", category="encoding") from None
    header, newline, payload = raw.partition("\n")
    header = header.removesuffix("\r")
    if not newline or not header.endswith(SPEC.write.suffix):
        raise ShellFacadeError("write requires cat > PATH <<'EOF' and an EOF closing line", category="invalid_write_envelope")
    path_text = header[len(SPEC.write.prefix):-len(SPEC.write.suffix)]
    words = _words(f"{SPEC.write.command} {path_text}")
    if len(words) != 2 or words[1].startswith("-"):
        raise ShellFacadeError("write requires exactly one path", category="invalid_write_envelope")
    path = _value("path", words[1])
    payload = payload[:-2] if payload.endswith("\r\n") else payload.removesuffix("\n")
    closing_start = payload.rfind("\n") + 1
    if payload[closing_start:] != SPEC.write.marker:
        raise ShellFacadeError("write requires an EOF closing line and no trailing action", category="invalid_write_envelope")
    content = payload[:closing_start]
    if "\x00" in content:
        raise ShellFacadeError("heredoc body must not contain NUL bytes", category="invalid_write_envelope")
    if any(line.removesuffix("\r") == SPEC.write.marker for line in content.split("\n")):
        raise ShellFacadeError("duplicate EOF closing line", category="invalid_write_envelope")
    arguments = {"path": path, "content": content}
    if len(json.dumps(arguments, ensure_ascii=False).encode("utf-8")) > MAX_TOOL_ARGUMENT_BYTES:
        raise ShellFacadeError("mapped arguments exceed the protocol byte limit", category="byte_limit")
    return ShellAction(SPEC.write.command, SPEC.write.operation, arguments)


def shell_contract() -> str:
    forms = []
    for command in SPEC.commands:
        flag_parts = [
            (flag.name + (" VALUE" if flag.kind != "switch" else ""))
            if flag.required
            else f"[{flag.name + (' VALUE' if flag.kind != 'switch' else '')}]"
            for flag in command.flags
        ]
        operand_parts = [operand.target.upper() for operand in command.operands]
        ordered = operand_parts + flag_parts if command.flags_after_operands else flag_parts + operand_parts
        forms.append(" ".join([command.name, *ordered]))
    return (
        f"{SPEC.version}: virtual commands, never a real shell. One command per action. "
        + "; ".join(forms)
        + f". Workspace-relative paths; quote spaces and literal patterns. Grep is literal. "
        f"Counts: 0..{SPEC.max_lines}; sed: 'X,Yp', positive inclusive lines. "
        f"Output is bounded: {SPEC.max_output_tokens} token budget, "
        f"{SPEC.max_results} results, depth {SPEC.max_depth}. "
        f"Write whole files only: {SPEC.write.prefix}PATH{SPEC.write.suffix}\nCONTENT\n{SPEC.write.marker}. "
        "Body is data; existing write checks/formatting apply. "
        "No other commands/flags, pipes, operators, expansion, escapes or redirection. "
        "Use commands to inspect and edit files first; never claim edits without a confirmed write. "
        f'Only after all requested work is done, stop running commands and reply with {SPEC.final_prefix}"summary". '
        f'Example final: {SPEC.final_prefix}"Done.". Example command: head -n 10 \'src/main.py\'.'
    )


def shell_reference() -> str:
    rows = ["| Command | Flags | Runtime operation |", "| --- | --- | --- |"]
    for command in SPEC.commands:
        flags = " ".join(flag.name for flag in command.flags) or "none"
        rows.append(f"| `{command.name}` | `{flags}` | `{command.operation}` |")
    rows.append(f"| `{SPEC.write.prefix}PATH{SPEC.write.suffix}` | `whole-file heredoc` | `{SPEC.write.operation}` |")
    return "\n".join(rows)


def format_shell_output(action: ShellAction, output: str, metadata: dict[str, Any]) -> str:
    """Shape only the model's presentation; retain authoritative host receipts."""
    if action.command != "cat" or not action.line_numbers or not output:
        return output
    start = max(1, int(metadata.get("start_line") or 1))
    lines = output.split("\n")
    terminated = lines[-1] == ""
    if terminated:
        lines.pop()
    numbered = "\n".join(f"{start + offset}\t{line}" for offset, line in enumerate(lines))
    return numbered + ("\n" if terminated else "")


def shell_grammar() -> str:
    rules = ["root ::= action | final | write", "action ::= " + " | ".join(f"command-{command.name}" for command in SPEC.commands)]
    for command in SPEC.commands:
        required_parts = []
        options = []
        for flag in command.flags:
            form = json.dumps(flag.name) + (" space argument" if flag.kind != "switch" else "")
            if flag.required:
                required_parts.append(f"space {form}")
            else:
                options.append(form)
        prefix = json.dumps(command.name) + "".join(required_parts)
        if options:
            rules.append(f"option-{command.name} ::= " + " | ".join(options))
            prefix += f" (space option-{command.name})*"
        for operand in command.operands:
            suffix = "space argument"
            prefix += f" ({suffix})?" if operand.default is not None else f" {suffix}"
        if options and command.flags_after_operands:
            prefix += f" (space option-{command.name})*"
        rules.append(f"command-{command.name} ::= {prefix}")
    marker = SPEC.write.marker
    body_forms = ['"\\n"']
    for index, character in enumerate(marker):
        prefix = json.dumps(marker[:index]) + " " if index else ""
        body_forms.append(prefix + f'[^\\x00\\n{character}] [^\\x00\\n]* "\\n"')
        if index:
            body_forms.append(json.dumps(marker[:index]) + ' "\\n"')
    body_forms.extend([
        json.dumps(marker) + ' [^\\x00\\r\\n] [^\\x00\\n]* "\\n"',
        json.dumps(marker + "\r") + ' [^\\x00\\n] [^\\x00\\n]* "\\n"',
    ])
    rules.extend([
        'write ::= ' + json.dumps(SPEC.write.prefix) + ' argument ' + json.dumps(SPEC.write.suffix)
        + ' newline body-line* ' + json.dumps(marker) + ' newline?',
        'body-line ::= ' + " | ".join(body_forms),
        'newline ::= "\\r"? "\\n"',
        'final ::= ' + json.dumps(SPEC.final_prefix) + ' json-string',
        r'json-string ::= "\"" json-char* "\""',
        r'json-char ::= [^"\\\x00-\x1f] | "\\" (["\\/bfnrt] | "u" hex hex hex hex)',
        'hex ::= [0-9a-fA-F]',
        'space ::= [ \\t]+',
        'argument ::= bare | single | double',
        'bare ::= [^ \\t\\r\\n\\x00-\\x1f\\x7f"\'\\\\;&|$`<>*?\\[\\]~]+',
        'single ::= "\'" [^\'\\r\\n\\x00-\\x1f\\x7f\\\\;&|$`<>]* "\'"',
        'double ::= "\\\"" [^"\\r\\n\\x00-\\x1f\\x7f\\\\;&|$`<>]* "\\\""',
    ])
    return "\n".join(rules) + "\n"


def parse_shell_response(raw: str) -> ShellAction | str:
    """Separate final-answer framing from executable dialect actions."""
    if not isinstance(raw, str) or len(raw) > SPEC.max_input_bytes:
        raise ShellFacadeError("response must be bounded UTF-8 text", category="byte_limit")
    try:
        if len(raw.encode("utf-8")) > SPEC.max_input_bytes:
            raise ShellFacadeError("response exceeds the byte limit", category="byte_limit")
        if raw.startswith(SPEC.final_prefix):
            content = json.loads(raw[len(SPEC.final_prefix):])
            if not isinstance(content, str):
                raise ShellFacadeError("final_response requires one JSON string", category="invalid_final_response")
            content.encode("utf-8")
            return content
    except (UnicodeEncodeError, json.JSONDecodeError, RecursionError):
        raise ShellFacadeError("final_response requires one valid UTF-8 JSON string", category="invalid_final_response") from None
    return parse_shell_action(raw)


def rescue_shell_read(raw: str) -> ShellAction | None:
    """Recover only one fully fenced read in an explicitly typed shell response.

    Do not scan prose, repair operands, unwrap writes, or interpret final answers.
    The original dialect parser and downstream runtime still validate authority.
    """
    if not isinstance(raw, str) or len(raw) > SPEC.max_input_bytes:
        return None
    if not raw.startswith(("```bash\n", "```sh\n", "```shell\n")):
        return None
    if len(raw.encode("utf-8", "surrogatepass")) > SPEC.max_input_bytes:
        return None
    lines = raw.removesuffix("\n").split("\n")
    if len(lines) != 3 or lines[-1] != "```":
        return None
    try:
        action = parse_shell_action(lines[1])
    except ShellFacadeError:
        return None
    return action if action.operation in {"repo.read", "repo.list", "repo.search"} else None
