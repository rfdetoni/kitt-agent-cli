"""User-facing scope diagnostics; these checks never grant filesystem access."""

from __future__ import annotations

import os
import shlex
from pathlib import Path, PureWindowsPath
from typing import Any

from kitt.domain.shell_facade import readonly_shell_progress_key, shell_command_script
from kitt.security.control_plane import is_private_toolchain_path


EXTERNAL_WRITE = "external_file_write"
WORKSPACE_SCOPE_REQUIRED = "WORKSPACE_SCOPE_REQUIRED"
WORKSPACE_SCOPE_REASON = "Workspace scope required:"
_FILE_TOOLS = frozenset({"read_file", "list_files", "search", "write_file", "create_directory", "security.scan"})
_PROCESS_TOOLS = frozenset({"run_command", "process.run", "process.start", "sandbox.run"})
# These standalone commands take paths as their non-option operands. Other
# commands and scripts rely on OS isolation, not shell or argv guesswork.
_FILE_COMMANDS = frozenset({"cat", "find", "head", "ls", "nl", "stat", "tail", "tree", "wc"})


class WorkspaceScopeRequired(PermissionError):
    """The operator must explicitly select a safe scope; ordinary approval cannot open it."""

    def __init__(self, path: str, *, symlink: bool = False):
        shown = repr(path[:1024] + ("…" if len(path) > 1024 else ""))
        if symlink:
            detail = f"symlink traversal refused for {shown}."
        else:
            detail = f"{shown} is outside the active workspace."
        super().__init__(
            f"{WORKSPACE_SCOPE_REASON} {detail} Do you want to select the smallest intended directory with /workspace "
            "(or kitt --root), or copy the intended file into the current workspace? "
            "No tool approval or autonomy mode can grant broader filesystem access."
        )

    @property
    def metadata(self) -> dict[str, Any]:
        return {"failure_kind": WORKSPACE_SCOPE_REQUIRED, "retry_same_command": False}


class ScopedExternalReaderRequired(WorkspaceScopeRequired):
    """Use the bounded reader instead of mounting host data into the subprocess."""

    def __init__(self, path: str):
        shown = repr(path[:1024] + ("…" if len(path) > 1024 else ""))
        PermissionError.__init__(
            self, f"Use repo.read with the exact absolute path {shown} for a regular external file. "
            "No approval is needed for that read; do not retry through shell. "
            "To list or search an outside directory, select it as a separate workspace.",
        )

    @property
    def metadata(self) -> dict[str, Any]:
        return {"failure_kind": "EXTERNAL_FILE_READER_REQUIRED", "retry_same_command": False}


class BroadFilesystemSearch(WorkspaceScopeRequired):
    """Reject an unbounded host-wide discovery, not an ordinary file read."""

    def __init__(self):
        PermissionError.__init__(
            self, "Broad filesystem search refused. Search the active workspace or an exact "
            "known project/dependency directory, inspect its manifest, or query the installed "
            "tool/package manager for its location. Do not scan the filesystem root or home.",
        )

    @property
    def metadata(self) -> dict[str, Any]:
        return {"failure_kind": "BROAD_FILESYSTEM_SEARCH", "retry_same_command": False}


def _check_broad_find(root: Path, cwd: Path, argv: list | tuple) -> None:
    # This is only a denial/pacing check. Do not use this permissive lexer
    # to grant authority or execute a decomposed shell command.
    script = shell_command_script(argv)
    if script is None:
        segments = [argv]
    else:
        if "find" not in script or len(script) > 8192:
            return
        try:
            lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            lexer.whitespace = " \t\r"
            segments = [[]]
            for word in lexer:
                if word in {";", "&&", "||", "|", "\n"}:
                    segments.append([])
                else:
                    segments[-1].append(word)
        except ValueError:
            return
    home = Path.home()
    filesystem_root = Path(root.anchor)
    for segment in segments:
        index = 0
        while index < len(segment) and "=" in segment[index] and segment[index].partition("=")[0].isidentifier():
            index += 1
        if index >= len(segment) or Path(segment[index]).name != "find":
            continue
        for operand in segment[index + 1:]:
            if operand in {"-H", "-L", "-P"}:
                continue
            if operand.startswith("-") or operand in {"!", "(", ")"}:
                break
            if operand in {"~", "$HOME", "${HOME}"}:
                raise BroadFilesystemSearch()
            candidate = Path(os.path.abspath(cwd / Path(os.path.expanduser(operand))))
            if candidate == filesystem_root or (
                (candidate in {home, home.parent} or candidate.parent == filesystem_root)
                and not candidate.is_relative_to(root)
            ):
                raise BroadFilesystemSearch()


def require_workspace_path(root: Path, value: object, *, cwd: Path | None = None) -> None:
    """Reject explicit out-of-scope paths lexically, without probing them."""
    if not isinstance(value, str) or not value or "\x00" in value:
        return
    portable = value.replace("\\", "/")
    path = Path(portable)
    if (
        portable == "~"
        or portable.startswith("~/")
        or (os.name != "nt" and PureWindowsPath(value).is_absolute())
    ):
        raise WorkspaceScopeRequired(value)
    # abspath normalizes dot/parent components without resolving symlinks.
    candidate = Path(os.path.abspath((cwd or root) / path))
    if not candidate.is_relative_to(root):
        raise WorkspaceScopeRequired(value)
    if is_private_toolchain_path(candidate.relative_to(root)):
        raise PermissionError("KITT toolchain settings are operator-only, not agent files")


def check_requested_workspace_paths(root: Path, operation: str, args: dict[str, Any]) -> None:
    """Preflight known path fields; execution still applies canonical/descriptor-based checks."""
    if operation.startswith("repo.") or operation in _FILE_TOOLS:
        for key in ("path", "file", "source", "destination", "target", "config_path"):
            require_workspace_path(root, args.get(key))
        paths = args.get("paths")
        if isinstance(paths, (list, tuple)):
            for path in paths[:64]:
                require_workspace_path(root, path)
    if operation in _PROCESS_TOOLS:
        cwd = args.get("cwd")
        require_workspace_path(root, cwd)
        argv = args.get("argv")
        if not isinstance(argv, (tuple, list)) or not argv or not isinstance(argv[0], str):
            return
        base = root / cwd if isinstance(cwd, str) and cwd else root
        _check_process_paths(root, base, argv)


def _check_process_paths(root: Path, cwd: Path, argv: list | tuple) -> None:
    if not all(isinstance(part, str) for part in argv):
        return
    _check_broad_find(root, cwd, argv)
    if (script := shell_command_script(argv)) is not None:
        tokens = readonly_shell_progress_key(script)
        if tokens is None:
            return
        # The existing literal read-only parser already rejects arbitrary shell
        # syntax. A complex script's only authority is the OS sandbox.
        start = 0
        for index, token in enumerate((*tokens, ";")):
            if token in {";", "&&", "||", "|", "\n"}:
                if index > start:
                    _check_file_command(root, cwd, tokens[start:index])
                start = index + 1
        return
    _check_file_command(root, cwd, argv)


def _check_file_command(root: Path, cwd: Path, argv: list | tuple) -> None:
    # The readonly parser permits a prefix of literal environment assignments.
    index = next((i for i, part in enumerate(argv)
                  if "=" not in part or not part.partition("=")[0].isidentifier()), None)
    if index is None:
        return
    executable = argv[index].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
    if executable not in _FILE_COMMANDS:
        return
    for operand in argv[index + 1:index + 64]:
        if operand.startswith("-"):
            if executable == "find":
                break  # Remaining values are find predicates, not traversal roots.
            continue
        if operand != "/dev/null":  # Virtual sandbox device, not a host data file.
            try:
                require_workspace_path(root, operand, cwd=cwd)
            except WorkspaceScopeRequired as exc:
                if executable in {"cat", "head", "nl", "stat", "tail", "wc"}:
                    path = os.path.abspath(cwd / Path(os.path.expanduser(operand)))
                    raise ScopedExternalReaderRequired(path) from exc
                raise
