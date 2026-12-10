"""Flags must survive concurrent writers without following predictable temp links."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import stat

import pytest

from kitt.settings.runtime_flags import (
    VERIFY_FULL_FLAG,
    get_runtime_flag,
    load_runtime_flags,
    set_runtime_flag,
)


def test_concurrent_writers_leave_valid_private_flags(tmp_path):
    target = tmp_path / "flags.json"
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda value: set_runtime_flag(VERIFY_FULL_FLAG, value, path=target),
                [True, False] * 16,
            )
        )
    assert results == [True, False] * 16
    assert type(load_runtime_flags(target)["flags"][VERIFY_FULL_FLAG]) is bool
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert not list(tmp_path.glob(".flags.json.*.tmp"))


def test_predictable_temp_symlink_cannot_overwrite_another_file(tmp_path):
    if os.name == "nt":
        pytest.skip("symlink creation requires Windows privileges")
    target = tmp_path / "flags.json"
    victim = tmp_path / "unrelated.txt"
    victim.write_text("preserve")
    target.with_suffix(".json.tmp").symlink_to(victim)
    assert set_runtime_flag(VERIFY_FULL_FLAG, True, path=target)
    assert victim.read_text() == "preserve"
    assert get_runtime_flag(VERIFY_FULL_FLAG, path=target)


def test_flags_do_not_coerce_non_boolean_values(tmp_path, monkeypatch):
    target = tmp_path / "flags.json"
    monkeypatch.delenv(VERIFY_FULL_FLAG, raising=False)
    target.write_text(json.dumps({"schema_version": 1, "flags": {VERIFY_FULL_FLAG: "false"}}))
    assert get_runtime_flag(VERIFY_FULL_FLAG, path=target) is False
    with pytest.raises(ValueError, match="boolean"):
        set_runtime_flag(VERIFY_FULL_FLAG, "false", path=target)
