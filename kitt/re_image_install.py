"""Install/verify dedicated RE Docker images without touching running guests.

Installer and operator CLI only. No Docker socket is shared with sandboxed
model tools; the host executes fixed image management commands.
"""
from __future__ import annotations

import subprocess

from kitt import vm_container
from kitt.vm_supervisor import VMError

# The Linux toolbox provides REA/Wine; analyzers have independent images.
_IMAGE_SPECS = (
    ("toolbox", "full", "full"),
    ("ghidra", "full", "ghidra"),
    ("frida", "full", "frida"),
)
_PROBES = {
    # Probe capabilities offline; resolved versions belong to build provenance.
    "full": ["sh", "-ec",
             "command -v rea; command -v wine; command -v wine-staging; rea --version"],
    "ghidra": ["sh", "-ec",
               "test -x /opt/ghidra/support/analyzeHeadless; "
               "test -s /usr/share/kitt/ghidra-source.tsv; "
               "/opt/ghidra/support/analyzeHeadless /tmp kitt-smoke "
               "-import /bin/true -noanalysis -deleteProject"],
    "frida": ["sh", "-ec",
              "command -v frida; python -c 'import frida; "
              "from importlib.metadata import version; "
              "print(frida.__version__); print(version(\"frida-tools\"))'"],
}


def status(*, runtime: str = "docker") -> dict:
    """Read-only local availability: do not install, pull or start guests."""
    try:
        docker = vm_container._runtime(runtime)
    except (OSError, subprocess.TimeoutExpired, VMError) as exc:
        return {
            "status": "BLOCKED_ENV", "reason": str(exc)[:240],
            "runtime": runtime, "images": {},
            "hint": "Docker Engine must be accessible to the operator, not merely in the agent tool sandbox",
        }
    images = {}
    for _, _, profile in _IMAGE_SPECS:
        tag = vm_container.IMAGES[profile]
        try:
            images[profile] = {
                "status": "READY",
                "image": tag,
                "image_id": vm_container._image_id(docker, tag),
                "smoke_verified": False,
            }
        except (OSError, subprocess.TimeoutExpired, VMError):
            images[profile] = {"status": "MISSING", "image": tag}
    return {
        "status": "READY" if all(x["status"] == "READY" for x in images.values())
        else "MISSING_IMAGES",
        "runtime": runtime, "images": images,
        "note": "Read-only status checks image IDs only; run images prepare for verified executables",
    }


def _smoke(binary: str, image_id: str, profile: str) -> None:
    """Run only a fixed, offline executable check for each image."""
    args = [
        binary, "run", "--rm", "--pull", "never", "--network", "none",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--read-only", "--pids-limit", "128",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m,mode=1777",
        "--env", "HOME=/tmp", "--env", "XDG_CONFIG_HOME=/tmp/.config",
        image_id, *_PROBES[profile],
    ]
    try:
        result = subprocess.run(args, capture_output=True, timeout=90, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VMError(f"{profile} image smoke check cannot run") from exc
    if result.returncode:
        raise VMError(f"{profile} image smoke check failed ({result.returncode})")


def prepare(*, runtime: str = "docker") -> dict:
    """Ensure all three RE images, preferring registry pull over local build.

    Existing validated local images are reused. No guest containers, disks,
    workspaces, or Windows licenses are changed. Unavailable images fail closed.
    """
    docker = vm_container._runtime(runtime)
    images = {}
    for kind, build_profile, profile in _IMAGE_SPECS:
        tag = vm_container.IMAGES[profile]
        image_id = None
        method = "existing"
        try:
            image_id = vm_container._image_id(docker, tag)
            _smoke(docker, image_id, profile)
        except (OSError, subprocess.TimeoutExpired, VMError) as initial_failure:
            # A tagged image can be corrupt, stale or missing required tools.
            # Reconcile on failed smoke too, not only on missing image ID.
            repaired = False
            recovery_failures: list[str] = []
            for recovery, method_name in (
                (vm_container.pull_image, "pulled"),
                (vm_container.build_image, "built"),
            ):
                try:
                    recovery(runtime=runtime, image=kind, profile=build_profile)
                    image_id = vm_container._image_id(docker, tag)
                    _smoke(docker, image_id, profile)
                except (OSError, subprocess.TimeoutExpired, VMError) as exc:
                    recovery_failures.append(
                        f"{method_name}: {type(exc).__name__}: {str(exc)[:160]}"
                    )
                    continue
                method = method_name
                repaired = True
                break
            if not repaired:
                raise VMError(
                    f"{profile} RE image could not be repaired: published-image pull and "
                    "local build both failed verification. Check Docker build "
                    "logs, disk space and access to the image registry. "
                    + "; ".join(recovery_failures)
                ) from initial_failure
        images[profile] = {"status": "READY", "image": tag,
                           "image_id": image_id, "source": method,
                           "smoke_verified": True}
    return {"status": "READY", "runtime": runtime, "images": images,
            "windows_guest_unchanged": True, "existing_containers_unchanged": True}
