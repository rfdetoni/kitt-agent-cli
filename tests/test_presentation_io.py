"""Presentation remains responsive and delegates bounded Git reads to its adapter."""

import asyncio
import subprocess
from threading import Event

from kitt.integrations.git import load_git_diff
from kitt.interface.tui.overlay_models import DiffViewerModel


def test_diff_loader_does_not_block_event_loop():
    started, release = Event(), Event()

    def load():
        started.set()
        assert release.wait(timeout=3)
        return "diff"

    async def run():
        model = DiffViewerModel(load)
        task = asyncio.create_task(model.reload())
        try:
            assert await asyncio.to_thread(started.wait, 1)
            assert not task.done()
        finally:
            release.set()
        await task
        assert model.diff_text == "diff"

    asyncio.run(run())


def test_diff_errors_are_visible():
    def fail():
        raise RuntimeError("unavailable")

    model = DiffViewerModel(fail)
    asyncio.run(model.reload())
    assert model.diff_text == "Failed to get diff: unavailable"


def test_git_diff_does_not_execute_repository_diff_programs(tmp_path):
    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init")
    path = tmp_path / "file.txt"
    path.write_text("before\n")
    git("add", "file.txt")
    path.write_text("after\n")
    marker = tmp_path / "must-not-execute"
    git("config", "diff.external", f"touch {marker}")
    diff = load_git_diff(tmp_path)
    assert "-before" in diff and "+after" in diff
    assert not marker.exists()


def test_git_branch_metadata_is_bounded_and_never_follows_head_symlinks(tmp_path):
    import os
    from kitt.integrations.git import read_git_branch_name

    metadata = tmp_path / ".git"
    metadata.mkdir()
    head = metadata / "HEAD"
    head.write_text("ref: refs/heads/feature\n")
    assert read_git_branch_name(tmp_path) == "feature"
    head.write_text("x" * 4097)
    assert read_git_branch_name(tmp_path) == ""
    if os.name != "nt":
        head.unlink()
        secret = tmp_path / "private"
        secret.write_text("private-content")
        head.symlink_to(secret)
        assert read_git_branch_name(tmp_path) == ""
