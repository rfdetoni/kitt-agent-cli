from __future__ import annotations

from pathlib import Path

from kitt.security.private_state import secure_read_bytes


def _resolve_git_dir(workspace_path: str | Path) -> Path | None:
    root = Path(workspace_path).expanduser().resolve()
    marker = root / ".git"
    if marker.is_dir():
        return marker
    if not marker.is_file():
        return None
    try:
        payload = (
            secure_read_bytes(marker, max_bytes=4096, require_private=False).decode("utf-8").strip()
        )
    except OSError, ValueError, UnicodeError:
        return None
    if not payload.startswith("gitdir:"):
        return None
    target = payload.split(":", 1)[1].strip()
    git_dir = Path(target)
    if not git_dir.is_absolute():
        git_dir = (root / git_dir).resolve()
    return git_dir if git_dir.is_dir() else None


def read_git_branch_name(workspace_path: str | Path) -> str:
    git_dir = _resolve_git_dir(workspace_path)
    if git_dir is None:
        return ""
    head = git_dir / "HEAD"
    try:
        payload = (
            secure_read_bytes(head, max_bytes=4096, require_private=False).decode("utf-8").strip()
        )
    except OSError, ValueError, UnicodeError:
        return ""
    if payload.startswith("ref:"):
        ref = payload.split(":", 1)[1].strip()
        prefix = "refs/heads/"
        return ref[len(prefix) :] if ref.startswith(prefix) else ref.rsplit("/", 1)[-1]
    return f"detached:{payload[:7]}" if payload else ""


def load_git_diff(workspace_path: str | Path) -> str:
    """Read a bounded diff without running repository-supplied diff programs."""
    from kitt.tools.process_runner import ProcessRunner

    result = ProcessRunner(
        str(workspace_path), max_output_bytes=256 * 1024, capture_window_bytes=256 * 1024
    ).run(
        [
            "git",
            "-c",
            "core.fsmonitor=false",
            "--no-pager",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
        ],
        timeout_seconds=5,
        sandbox_profile="read-only",
    )
    if result.timed_out:
        return "Failed to get diff: timed out."
    if result.returncode != 0:
        return "Failed to get diff: " + (result.stderr or f"Git exited with {result.returncode}")
    return result.stdout or "No uncommitted changes."
