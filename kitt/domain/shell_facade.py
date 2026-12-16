"""Shell wire framing: map an untrusted script to the governed process runner."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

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
    arguments = {"argv": ["sh", "-c", raw], "shell_session": True}
    envelope = {"operation": "process.run", "arguments": arguments}
    if (len(encoded) > SPEC.max_input_bytes or
            len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_TOOL_ARGUMENT_BYTES):
        raise ShellFacadeError("action exceeds the byte limit", category="byte_limit")
    return ShellAction("sh", "process.run", arguments)


def shell_contract() -> str:
    return (
        'Return exactly one JSON object {"type":"shell","content":"script"} '
        'to execute a Unix POSIX shell script with sh -c in the workspace. '
        "Pipes, expansions, redirections and multiline scripts are supported. "
        "The shell retains its working directory, variables and functions across actions in this conversation. "
        "Execution uses the host's process permissions and sandbox. "
        "Inspect command results before reporting success. "
        'When finished, return {"type":"final","content":"summary"}. '
        'Escape newlines and quotes in JSON strings.'
    )


def shell_reference() -> str:
    return 'Send {"type":"shell","content":"script"}; scripts run via `sh -c` through `process.run`.'


def format_shell_output(action: ShellAction, output: str, metadata: dict[str, Any]) -> str:
    return output


def shell_grammar() -> str:
    # Shell parsing belongs to sh; the grammar describes only the JSON envelope.
    return (
        'root ::= "{" ws "\\"type\\"" ws ":" ws ("\\"shell\\"" | "\\"final\\"") '
        'ws "," ws "\\"content\\"" ws ":" ws string ws "}" ws\n'
        'ws ::= [ \\t\\n\\r]*\n'
        'string ::= "\\"" ([^"\\\\\\x00-\\x1f] | "\\\\" '
        '(["\\\\/bfnrt] | "u" [0-9a-fA-F] [0-9a-fA-F] [0-9a-fA-F] [0-9a-fA-F]))* "\\""\n'
    )


def parse_shell_response(raw: str) -> ShellAction | str:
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
        return content if envelope["type"] == "final" else parse_shell_action(content)
    except ShellFacadeError:
        raise
    except (UnicodeEncodeError, json.JSONDecodeError, RecursionError, ValueError):
        raise ShellFacadeError("response requires a valid shell or final JSON envelope", category="invalid_action") from None


def shell_envelope_schema() -> dict[str, Any]:
    """Return the JSON Schema equivalent of ``shell_grammar()``."""
    return {
        "type": "object",
        "properties": {
            "type": {"type": "string", "enum": ["shell", "final"]},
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
