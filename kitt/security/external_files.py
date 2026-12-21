"""Narrow host broker for explicit outside-workspace regular files, never subprocesses."""

from __future__ import annotations

import os
from pathlib import Path

from kitt.domain.shell_facade import readonly_shell_progress_key, shell_command_script
from kitt.security.capabilities import CAP_REPO_READ, CAP_REPO_WRITE
from kitt.security.path_policy import FORBIDDEN_EXTS, FORBIDDEN_NAMES
from kitt.security.workspace_fs import WorkspaceFileSystem
from kitt.security.workspace_scope import EXTERNAL_WRITE as EXTERNAL_FILE_WRITE_TOOL
from kitt.tools.models import ToolResult


_MAX_FILE_BYTES = 1024 * 1024
_DEFAULT_READ_BYTES = 4800
_PRIVATE = FORBIDDEN_NAMES | {
    ".git", ".kitt", ".codex", ".docker", ".gradle", ".mozilla",
    ".password-store", "keyrings", ".netrc", ".git-credentials",
    ".npmrc", ".pypirc", "id_ed25519", "id_ecdsa", "secrets.yml",
    "secrets.yaml", "secrets.json", "credentials.json", "credentials.toml",
    "application_default_credentials.json",
}
_SYSTEM = {"bin", "boot", "dev", "etc", "lib", "lib64", "proc", "run", "sbin", "sys", "usr"}
_PRIVATE_CONFIG_DIRS = {"gcloud", "gh", "glab", "google-chrome", "chromium", "pip", "1password"}


def requested_external_file(workspace: Path, value: object) -> Path | None:
    if not isinstance(value, str) or not value or len(value) > 4096 or "\x00" in value:
        return None
    value = os.path.expanduser(value) if value.startswith("~/") else value
    raw = Path(value)
    path = Path(os.path.abspath(workspace / raw))
    if os.name == "posix" and path.anchor == "//":
        path = Path("/", *path.parts[1:])
    if path.is_relative_to(workspace) or not raw.is_absolute():
        return None  # Only explicit absolute paths (including ~/...) can select an external item.
    # No symlink or parent traversal is normalized into a different approval target.
    if ".." in raw.parts or not path.name:
        raise PermissionError("External access requires an exact absolute file path")
    return path


def literal_cat_target(workspace: Path, args: dict) -> Path | None:
    """Recognize one exact literal cat, not shell syntax or a mount request."""
    argv = args.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(item, str) for item in argv):
        return None
    script = shell_command_script(argv)
    words = readonly_shell_progress_key(script) if script is not None else argv
    if (
        not words or len(words) != 2 or words[0] != "cat"
        or (script is not None and any(ch in words[1] for ch in "~$`*?["))
    ):
        return None
    return requested_external_file(workspace, words[1])


def _file_system(path: Path) -> tuple[WorkspaceFileSystem, Path]:
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW") or os.geteuid() == 0:
        raise PermissionError("External file access requires a non-root POSIX host with no-follow support")
    parts = [part.casefold() for part in path.parts[1:]]
    configured = os.environ.get("KITT_HOME", "").strip()
    private_root = Path(os.path.abspath(os.path.expanduser(configured))) if configured else Path.home() / ".kitt"
    if (
        not parts or parts[0] in _SYSTEM
        or any(part in _PRIVATE or part.startswith(".env") for part in parts)
        or any(
            first == ".config" and second in _PRIVATE_CONFIG_DIRS
            for first, second in zip(parts, parts[1:], strict=False)
        )
        or path.suffix.casefold() in FORBIDDEN_EXTS
        or (".m2" in parts and any(part.startswith("settings") for part in parts))
        or path.is_relative_to(private_root)
    ):
        raise PermissionError("Protected external file is not available")
    return (
        WorkspaceFileSystem(path.anchor, _MAX_FILE_BYTES, regular_file_owner=os.geteuid()),
        path.relative_to(path.anchor),
    )


def execute_external_file(
    registry, tool_name: str, path: Path, args: dict, *,
    context, grant, expected_approval_id, turn_id: str, conversation_id: str, workspace_id: str,
) -> ToolResult:
    """Read or replace precisely one user-owned file; save exact authority after explicit approval."""
    write = tool_name != "read_file"
    capability = CAP_REPO_WRITE if write else CAP_REPO_READ
    if (
        context is None or context.is_path_scoped or not context.has_capability(capability)
        or (context.principal_type != "USER"
            and not (context.principal_type == "GOAL" and context.fencing_token))
    ):
        return ToolResult(False, "", "External files require an unscoped user principal with the requested capability.")
    if write and getattr(registry.policy.autonomy, "level", "") == "read_only":
        return ToolResult(False, "", "External writes are disabled in read-only mode.")
    if tool_name == EXTERNAL_FILE_WRITE_TOOL and grant is None:
        return ToolResult(False, "", "An exact external file approval grant is required.")
    try:
        fs, relative = _file_system(path)
        if not write:
            if args.get("around_symbol") or args.get("count_lines") or "start_byte" in args:
                raise ValueError("External reads accept a text path and bounded line ranges only")
            limit = min(16000, max(64, int(args.get("max_tokens") or 1200)) * 4)
            limit = min(limit, int(args.get("max_bytes") or _DEFAULT_READ_BYTES))
            if limit < 1:
                raise ValueError("External read byte limit must be positive")
            data = fs.read(relative)
            if b"\x00" in data.content:
                raise ValueError("External read is available only for text files")
            lines = data.content.decode("utf-8").splitlines(keepends=True)
            start = max(1, int(args.get("start_line") or 1))
            end = int(args.get("end_line") or start + 119)
            if end < start:
                raise ValueError("Invalid external read line range")
            block = "".join(lines[start - 1:end]).encode("utf-8")
            output = block[:limit].decode("utf-8", errors="ignore")
            return ToolResult(
                True, output, bytes_count=len(output.encode("utf-8")),
                truncated=len(block) > limit or end < len(lines),
                metadata={"external_file": True, "start_line": start},
            )

        content = args.get("content")
        if not isinstance(content, str) or len(content.encode("utf-8")) > _MAX_FILE_BYTES:
            raise ValueError("External write requires UTF-8 text within 1 MiB")
        identity = f"{context.principal_type}:{context.principal_id}"
        manager = registry.approval_manager
        remembered = manager.check_remembered(
            EXTERNAL_FILE_WRITE_TOOL, str(path), conversation_id,
            workspace_id=workspace_id, executable_identity=identity,
        )
        if remembered == "deny":
            raise PermissionError("External file write is denied by the saved exact permission")
        current = fs.read(relative)
        if b"\x00" in current.content:
            raise ValueError("External write is available only for text files")
        current.content.decode("utf-8")  # Refuse changing binary files through this text tool.
        requested_hash = args.get("expected_content_hash")
        if requested_hash is not None and requested_hash != current.sha256:
            raise PermissionError("External file changed since approval or inspection; no write was made.")
        payload = {"path": str(path), "content": content, "expected_content_hash": current.sha256}
        if grant is None and remembered != "allow":
            return ToolResult(
                False, "",
                f"Approve replacing {str(path)!r}? Yes remembers permission for only this exact file in this workspace.",
                requires_approval=True,
                metadata={
                    "approval_action": EXTERNAL_FILE_WRITE_TOOL, "resume_tool_name": EXTERNAL_FILE_WRITE_TOOL,
                    "approval_payload": payload, "external_file": True,
                },
            )
        if grant is not None and not manager.validate_and_consume(
            grant, registry.policy.generate_action_hash(EXTERNAL_FILE_WRITE_TOOL, payload),
            turn_id, conversation_id, workspace_id, expected_approval_id=expected_approval_id,
        ):
            raise PermissionError("External file approval does not match this exact write")
        fs.atomic_write(
            relative, content, expected_sha256=current.sha256, expected_exists=True,
        )
        suffix = ""
        if grant is not None and remembered != "allow":
            try:
                manager.remember(
                    EXTERNAL_FILE_WRITE_TOOL, str(path), "allow", scope="workspace",
                    workspace_id=workspace_id, executable_identity=identity,
                )
            except Exception:
                suffix = " Exact permission could not be saved; next write will ask again."
        return ToolResult(True, f"Updated {str(path)!r}.{suffix}", metadata={"external_file": True})
    except (OSError, ValueError, UnicodeError) as exc:
        return ToolResult(False, "", f"External file access refused: {exc}", metadata={"external_file": True})
