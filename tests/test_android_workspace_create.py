import errno
import os
import sys
from unittest.mock import patch
import pytest
from kitt.security.workspace_fs import WorkspaceFileSystem

@pytest.mark.skipif(os.name == "nt", reason="POSIX only")
def test_android_link_denial_uses_exclusive_create(tmp_path):
    fs = WorkspaceFileSystem(tmp_path)
    with patch.object(sys, "platform", "android"), patch("os.link", side_effect=PermissionError(errno.EACCES, "denied")):
        fs.atomic_write("index.html", "Olá", expected_exists=False)
    assert (tmp_path / "index.html").read_text() == "Olá"
    assert list(tmp_path.iterdir()) == [tmp_path / "index.html"]

@pytest.mark.skipif(os.name == "nt", reason="POSIX only")
def test_android_link_denial_never_clobbers_racing_target(tmp_path):
    fs = WorkspaceFileSystem(tmp_path)
    def denied(*args, **kwargs):
        (tmp_path / "index.html").write_text("other writer")
        raise PermissionError(errno.EACCES, "denied")
    with patch.object(sys, "platform", "android"), patch("os.link", side_effect=denied):
        with pytest.raises(FileExistsError):
            fs.atomic_write("index.html", "new", expected_exists=False)
    assert (tmp_path / "index.html").read_text() == "other writer"
