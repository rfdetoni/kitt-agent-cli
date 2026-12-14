from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import threading
from kitt import update_check


def test_cli_help_imports_only_command_infrastructure():
    probe = """import sys
from kitt.interface.cli.main import main
try:
    main(['--help'])
except SystemExit as exc:
    assert exc.code in (None, 0)
modules = [m for m in sys.modules if m == 'kitt' or m.startswith('kitt.')]
assert len(modules) < 60, modules
assert 'kitt.composition.runtime' not in modules
assert not any(m.startswith('kitt.interface.tui') for m in modules)
"""
    subprocess.run([sys.executable, "-c", probe], capture_output=True,
                   check=True, timeout=10, cwd=Path(__file__).resolve().parents[1])


def test_update_cache_uses_ttl_and_atomic_complete_json(tmp_path, monkeypatch):
    calls = []
    now = [10000.0]
    monkeypatch.setattr(update_check.time, "time", lambda: now[0])
    monkeypatch.setattr(update_check, "_fetch_lock", lambda timeout: calls.append(timeout) or {"components": {}})
    state = tmp_path / "installed-state.json"
    assert update_check._cached_lock(state, .8) == {"components": {}}
    assert update_check._cached_lock(state, .8) == {"components": {}}
    assert calls == [.8]
    now[0] += 3601
    assert update_check._cached_lock(state, .8) == {"components": {}}
    assert calls == [.8, .8]
    assert json.loads((tmp_path / "update-check-cache.json").read_text())["checked_at"] == now[0]
    assert not list(tmp_path.glob(".update-check-*"))


def test_update_worker_is_nonblocking_and_single_use(monkeypatch):
    release = threading.Event()
    entered = threading.Event()
    calls = []

    def notify(**kwargs):
        calls.append(kwargs)
        entered.set()
        release.wait(2)

    monkeypatch.setattr(update_check, "_update_thread", None)
    monkeypatch.setattr(update_check, "notify_if_update_available", notify)
    try:
        update_check.start_update_check(component="agent-cli")
        assert entered.wait(1)
        assert not release.is_set()
        update_check.start_update_check(component="agent-cli")
        assert calls == [{"component": "agent-cli"}]
    finally:
        release.set()
        update_check._update_thread.join(timeout=2)
    assert not update_check._update_thread.is_alive()
