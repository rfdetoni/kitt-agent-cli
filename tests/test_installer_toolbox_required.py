"""Test mandatory Toolbox installation without provisioning or stopping real services."""
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def test_legacy_native_opt_out_fails_before_install():
    result = subprocess.run(["bash", str(ROOT / "install.sh"), "--no-native"],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode != 0
    assert "Toolbox is mandatory" in result.stderr


def test_native_build_and_engine_failures_stop_installation(tmp_path):
    text = (ROOT / "install.sh").read_text()
    snippet = text[text.index("# The native Toolbox is a required"):text.index("\nln -sfn")]
    fake = tmp_path / "python"
    fake.write_text("""#!/bin/sh
case "$1" in
  -m) exit 0 ;;
  -c) [ "$MODE" = backend_failure ] && exit 1; echo rust; exit 0 ;;
  *) [ "$MODE" = build_failure ] && exit 1
     [ "$MODE" = missing_wheel ] || touch "$DIST/kitt_native-test.whl"
     exit 0 ;;
esac
""")
    fake.chmod(0o755)
    env = dict(os.environ, TOOLBOX_REPO="unused", TOOLBOX_REF="unused",
               TOOLBOX_SRC=str(tmp_path), VPY=str(fake), SRC=str(tmp_path),
               DIST=str(tmp_path / "dist"))
    for mode, expected in (("build_failure", False), ("missing_wheel", False),
                           ("backend_failure", False), ("success", True)):
        result = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", "sync_repo() { :; }\n" + snippet],
            env=dict(env, MODE=mode), capture_output=True, text=True, timeout=5,
        )
        assert (result.returncode == 0) is expected, (mode, result.stderr)


def test_windows_requires_native_engine_before_launcher():
    text = (ROOT / "install.ps1").read_text()
    assert "KITT Toolbox is mandatory" in text
    assert "KITT Toolbox native build failed" in text
    assert text.index("KITT Toolbox native engine is unavailable") < text.index("Set-Content -Path $Launcher")
