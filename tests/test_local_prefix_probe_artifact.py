import json
import os

import pytest

from benchmarks import local_prefix_cache


@pytest.mark.skipif(os.name == "nt", reason="Unix symlink and private-mode invariant")
def test_probe_artifact_does_not_follow_shared_tmp_symlinks(tmp_path, monkeypatch):
    target = tmp_path / "unrelated-config"
    target.write_text("preserve")
    output = tmp_path / "kitt-local-cache-proof.json"
    output.symlink_to(target)
    monkeypatch.setattr(local_prefix_cache, "OUTPUT", output)
    local_prefix_cache._write_artifact({"prefix_bytes": 336})
    assert target.read_text() == "preserve"
    assert not output.is_symlink()
    assert json.loads(output.read_text()) == {"prefix_bytes": 336}
    assert output.stat().st_mode & 0o777 == 0o600


def test_probe_artifact_failure_keeps_previous_measurement_and_cleans_stage(tmp_path, monkeypatch):
    output = tmp_path / "kitt-local-cache-proof.json"
    output.write_text("previous")
    monkeypatch.setattr(local_prefix_cache, "OUTPUT", output)
    with pytest.raises(TypeError):
        local_prefix_cache._write_artifact({"bad": object()})
    assert output.read_text() == "previous"
    assert not list(tmp_path.glob(".kitt-prefix-*"))
