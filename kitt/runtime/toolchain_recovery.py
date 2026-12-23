"""Host-only recovery for literal validation gates with a cold offline cache."""
from __future__ import annotations

import hashlib
import logging
import re
import shlex
import shutil
import sqlite3
import tomllib
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

from defusedxml import ElementTree

from kitt.domain.redaction import redact
from kitt.domain.toolchain_recovery import (
    NPM_BOOTSTRAP_STEP, classify_toolchain_failure, literal_validation_command, recovery_recipe,
)
from kitt.runtime.models import SafeRuntimeResult
from kitt.runtime.state import RuntimeStateStore
from kitt.security.capabilities import CAP_PROCESS_RUN, CAP_REPO_WRITE
from kitt.security.path_policy import PathPolicy
from kitt.security.workspace_fs import WorkspaceFileSystem

logger = logging.getLogger(__name__)

PREPARE = "project.prepare"
_STATE_PREFIX = "project.toolchain-recovery:"
_GAV = re.compile(r"(?<![\w.-])([a-z0-9_.-]{1,100}):([a-z0-9_.-]{1,100}):(jar|pom):([a-z0-9_.-]{1,80})(?![\w.:/-])", re.I)
_CACHE_PATH = re.compile(r"[a-zA-Z0-9_./-]{1,192}")


@dataclass(frozen=True)
class RecoveryGate:
    toolchain: str
    project: str
    cache: str
    argv: tuple[str, ...]
    offline_argv: tuple[str, ...]
    step: str
    input_hash: str
    workspace: Path
    bootstrap_prefix: str = ""

    @property
    def key(self):
        scope = f"{self.toolchain}:{self.project}:{self.cache}"
        return _STATE_PREFIX + hashlib.sha256(scope.encode()).hexdigest()[:32]


def _checked_cache(fs, raw):
    if not isinstance(raw, str) or not _CACHE_PATH.fullmatch(raw):
        raise ValueError("Unsupported cache path")
    if PureWindowsPath(raw).drive and not Path(raw).is_absolute():
        raise ValueError("Cache must be in the workspace")
    path = Path(raw)
    if path.is_absolute():
        path = path.relative_to(fs.root)
    cache = fs.relative(path)
    if cache == "." or cache.split("/")[0] in {"src", "target", "pom.xml", ".mvn"}:
        raise ValueError("Cache must be a dedicated workspace directory")
    target = fs.absolute_lexical(cache)
    safe, resolved, _ = PathPolicy(fs.root).validate_path(cache)
    if not safe or resolved != target:
        raise ValueError("Cache must be a dedicated workspace directory without links")
    for parent in (*reversed(target.parents), target):
        if parent != fs.root and parent.is_relative_to(fs.root) and (
            parent.is_symlink() or parent.exists() and not fs.is_safe_directory(parent.relative_to(fs.root))
        ):
            raise ValueError("Cache must not traverse symlinks or regular files")
    return cache


def context_for_tool(ctx):
    registry = ctx.registry
    root = getattr(registry, "root_path", None)
    if ctx.security_context is None or root is None:
        return None
    db = getattr(registry, "db", None)
    return SimpleNamespace(
        root=root, registry=registry, conversation_id=ctx.conversation_id,
        workspace_id=ctx.workspace_id, state=(
            RuntimeStateStore(db, ctx.workspace_id, ctx.conversation_id) if db is not None else None
        ),
    )


def _single_project(recipe, manifest):
    """Do not authorize a dependency plan that omits other project manifests."""
    if recipe.toolchain == "maven":
        root = ElementTree.fromstring(manifest)
        return root.tag.rsplit("}", 1)[-1] == "project" and not any(
            node.tag.rsplit("}", 1)[-1] in {"modules", "extensions"} for node in root.iter()
        )
    if recipe.toolchain == "npm":
        import json

        model = json.loads(manifest)
        return isinstance(model, dict) and not model.get("workspaces")
    if recipe.toolchain == "go":
        text = manifest.decode("utf-8")
        # Refuse all replacements, including remote replacements and block form.
        # The snapshot has a different location from go.mod; no local path
        # may become reinterpreted relative to the staged copy.
        return not re.search(r"(?m)^\s*replace\b", text)
    config = tomllib.loads(manifest.decode("utf-8"))
    if recipe.toolchain == "cargo":
        return "workspace" not in config
    return not config.get("tool", {}).get("uv", {}).get("workspace")


def candidate(runtime, args, security):
    if (
        security is None or getattr(security, "is_path_scoped", False)
        or not {CAP_PROCESS_RUN, CAP_REPO_WRITE} <= (getattr(security, "capabilities", None) or frozenset())
        or args.get("cwd") not in {None, "", "."} or args.get("network", False) is not False
    ):
        return None
    fs = WorkspaceFileSystem(runtime.root, max_file_bytes=2 * 1024 * 1024)
    cache = {}
    def is_regular(path):
        try:
            if path not in cache:
                cache[path] = fs.read(path)
            return cache[path] is not None
        except FileNotFoundError:
            cache[path] = None
            return False
    try:
        recipe = recovery_recipe(args.get("argv") or (), is_regular=is_regular)
        if recipe is None:
            return None
        bootstrap = recipe.step == NPM_BOOTSTRAP_STEP
        if bootstrap:
            # A non-existing, direct child only; no generator replay over a
            # pre-existing or partially generated project.
            target = fs.absolute_lexical(recipe.project)
            if target.exists() or target.is_symlink():
                return None
        if recipe.toolchain == "npm" and not bootstrap:
            from kitt.tools.build_detector import BuildDetector

            # npm can turn untrusted scripts into shallow false green gates.
            # Require the same literal, supported check as project.test/build.
            steps = BuildDetector(str(fs.root)).project_steps().get("node", ())
            if not any(step.name == recipe.step and tuple(step.argv) == tuple(recipe.offline_argv) for step in steps):
                return None
        repo = _checked_cache(fs, recipe.cache)
        environment_dir = {"npm": "node_modules", "python": ".venv"}.get(recipe.toolchain)
        if environment_dir:
            _checked_cache(fs, environment_dir)
        # The Maven startup files can override the command/cache or cause
        # project extension execution before dependency provisioning.
        for path in ((".mvn/extensions.xml", ".mvn/jvm.config", ".mvn/maven.config")
                     if recipe.toolchain == "maven" else ()):
            if (fs.root / path).exists() or (fs.root / path).is_symlink():
                return None
        checks = []
        if bootstrap:
            checks = [("generator", tuple(recipe.offline_argv)), ("destination-absent", recipe.project)]
        else:
            for path in sorted(set(recipe.required_files) | {recipe.project}):
                if not is_regular(path):
                    return None
                checks.append((path, cache[path].sha256))
            if not _single_project(recipe, cache[recipe.project].content):
                return None
        input_hash = hashlib.sha256(repr(checks).encode()).hexdigest()
        online = tuple(recipe.argv)
        prefix = ""
        if bootstrap:
            nonce = hashlib.sha256(f"{security.turn_id}:{input_hash}".encode()).hexdigest()[:32]
            prefix = _checked_cache(fs, f"{repo}/bootstrap-{nonce}")
            online = _npm_bootstrap_command((*online[:-1], f"--prefix={prefix}", online[-1]))
        if recipe.toolchain == "go":
            # Bind a unique snapshot destination to the exact approved turn
            # and original manifest checksums. Go may rewrite its -modfile;
            # never give the online operation the real project manifests.
            nonce = hashlib.sha256(f"{security.turn_id}:{input_hash}".encode()).hexdigest()[:32]
            snapshot = f"{repo}/kitt-recovery-{nonce}.mod"
            online = (*online, f"-modfile={snapshot}")
        return RecoveryGate(
            recipe.toolchain, recipe.project, repo, online,
            tuple(recipe.offline_argv), recipe.step, input_hash, fs.root, prefix,
        )
    except (OSError, ValueError, TypeError, AttributeError, RecursionError, ElementTree.ParseError):
        return None


def effective_args(args, gate):
    if gate is None:
        return args
    argv = list(gate.offline_argv)
    if gate.toolchain == "python":
        requested = literal_validation_command(args["argv"])
        if requested and "--no-sync" not in requested[1]:
            # Let an ordinary *offline* uv run report missing sync artifacts.
            # The approved replay uses --no-sync only after successful sync.
            argv.remove("--no-sync")
    return {**{key: value for key, value in args.items() if key != "shell_session"},
            "argv": argv, "cwd": "."}


def _dependency_blocker(kind):
    return isinstance(kind, str) and (
        kind.endswith("_DEPENDENCIES_UNAVAILABLE") or kind == "TOOLCHAIN_CACHE_INCOMPLETE"
    )


def _maven_download_argv(gate, output):
    # go-offline does not necessarily discover providers loaded dynamically by
    # test plugins. The exact unresolved coordinate is an untrusted suggestion,
    # never authority: it must appear in the one-use approval, not a shell.
    if gate.toolchain == "maven" and "Non-resolvable parent POM" not in output[:32768]:
        for line in output[:32768].splitlines():
            if "The following artifacts could not be resolved:" not in line:
                continue
            matches = _GAV.findall(line.split("The following artifacts could not be resolved:", 1)[1])
            unique = list(dict.fromkeys(matches))
            if len(unique) != 1:
                break
            group, artifact, kind, version = unique[0]
            if any(part in {"", ".", ".."} for part in [*group.split("."), artifact, version]):
                break
            return (
                *gate.argv[:-1], "org.apache.maven.plugins:maven-dependency-plugin:3.8.1:get",
                f"-Dartifact={group}:{artifact}:{version}:{kind}",
            )
    return gate.argv


def _artifact_paths(cache, output):
    result = []
    for group, artifact, kind, version in _GAV.findall(output[:16000]):
        if any(part in {"", ".", ".."} for part in [*group.split("."), artifact, version]):
            continue
        path = f"{cache}/{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}.{kind}"
        if path not in result:
            result.append(path)
        if len(result) == 8:
            break
    return result


def _artifact_stamp(root, paths):
    fs = WorkspaceFileSystem(root)
    result = {}
    for path in paths:
        try:
            item = fs.stat_regular(path)
            result[path] = [item.size, item.change_stamp]
        except (OSError, ValueError):
            result[path] = None
    return result


def _cache_generation(gate):
    fs = WorkspaceFileSystem(gate.workspace)
    relevant = [gate.cache]
    if gate.toolchain == "npm":
        relevant.append("node_modules")
    if gate.toolchain == "cargo":
        relevant.extend(f"{gate.cache}/registry/{part}" for part in ("cache", "index", "src"))
    if gate.toolchain == "python":
        relevant.extend((".venv", ".venv/bin", ".venv/Lib"))
    if gate.toolchain == "go":
        relevant.extend((f"{gate.cache}/cache", f"{gate.cache}/cache/download"))
    result = {}
    for path in relevant:
        try:
            if fs.is_safe_directory(path):
                info = fs.absolute_lexical(path).stat(follow_symlinks=False)
                result[path] = [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]
            else:
                result[path] = None
        except OSError:
            result[path] = None
    return result


def _cached(runtime, gate):
    try:
        state = runtime.state.get(gate.key) if runtime.state is not None else None
    except (ValueError, sqlite3.Error):
        return None
    if not isinstance(state, dict) or state.get("plan", {}).get("input_hash") != gate.input_hash:
        return None
    if (
        state.get("artifacts") != _artifact_stamp(gate.workspace, state.get("artifacts", {}))
        or state.get("cache_generation") != _cache_generation(gate)
    ):
        return None
    return state


def blocked(runtime, gate, operation):
    previous = _cached(runtime, gate)
    if previous is None:
        return None
    return SafeRuntimeResult(
        False, operation,
        error=f"Offline {gate.toolchain} is blocked: required artifacts are still missing. "
              "Approve the pending dependency download, or change the project manifests/cache before retrying.",
        metadata={"failure_kind": previous["failure_kind"], "retry_same_command": False},
    )


def attach_literal_gate_receipt(gate, argv, metadata):
    """Record isolated outcomes; a generator is not a build/test validator."""
    sandbox = metadata.get("sandbox") or {}
    observed = (
        sandbox.get("strong") is True and sandbox.get("network_isolated") is True
        and type(metadata.get("returncode")) is int and metadata["returncode"] == 0
        and metadata.get("timed_out") is False and metadata.get("cancelled") is False
    )
    if gate.step == NPM_BOOTSTRAP_STEP:
        created = observed and WorkspaceFileSystem(gate.workspace).is_safe_directory(gate.project)
        metadata["bootstrap_receipt"] = {
            "target": gate.project, "argv": list(argv), "state": "CREATED" if created else "UNCONFIRMED",
        }
        if not created:
            metadata.update(failure_kind="BOOTSTRAP_RESULT_UNCONFIRMED", retry_same_command=False)
            return "Offline generator did not create the expected workspace directory."
    elif observed:
        metadata["literal_validation_receipt"] = {
            "argv": list(argv), "step": gate.step, "state": "OUTCOME_SUPPORTED",
        }
    return None


def offer(runtime, gate, result, turn_id):
    """Attach one persistent approval without another model request."""
    data = result.data if isinstance(result.data, dict) else {}
    meta = result.metadata or {}
    sandbox = meta.get("sandbox") or {}
    if (
        runtime.state is None or result.success or result.requires_approval
        or not _dependency_blocker(meta.get("failure_kind"))
        or sandbox.get("strong") is not True or sandbox.get("network_isolated") is not True
    ):
        return result
    if gate.step == NPM_BOOTSTRAP_STEP:
        target = gate.workspace / gate.project
        if target.exists() or target.is_symlink():
            return result
    output = f"{data.get('stderr', '')}\n{data.get('stdout', '')}" if data else str(result.data or "")
    plan = {
        "toolchain": gate.toolchain, "project": gate.project, "cwd": ".", "cache": gate.cache,
        "argv": list(_maven_download_argv(gate, output)), "network": True, "offline_argv": list(gate.offline_argv),
        "input_hash": gate.input_hash, "turn_id": turn_id,
    }
    artifacts = _artifact_paths(gate.cache, output) if gate.toolchain == "maven" else []
    record = {
        "plan": plan, "failure_kind": meta["failure_kind"],
        "artifacts": _artifact_stamp(gate.workspace, artifacts), "cache_generation": _cache_generation(gate),
    }
    try:
        previous = runtime.state.get(gate.key)
        if _cached(runtime, gate) is not None or not runtime.state.set(
            gate.key, record, ttl_seconds=86400, expected_value=previous,
        ):
            return blocked(runtime, gate, result.operation) or result
    except (ValueError, sqlite3.Error):
        return result
    return SafeRuntimeResult(
        False, PREPARE, error=f"{gate.toolchain} is installed, but the workspace cache is incomplete. "
        + ("Approve one public registry package download; KITT will then run the exact generator offline."
           if gate.step == NPM_BOOTSTRAP_STEP else
           "Approve one dependency download; KITT will then rerun the original check offline."),
        requires_approval=True, approval_action=PREPARE, approval_payload=plan,
        required_capability=CAP_PROCESS_RUN,
        metadata={"failure_kind": "TOOLCHAIN_CACHE_INCOMPLETE", "retry_same_command": False},
    )


def _receipt(result, *, isolated):
    return (
        result.sandbox_strong is True and result.sandbox_network_isolated is isolated
        and type(result.returncode) is int and not result.timed_out and not result.cancelled
    )


def _go_download(gate, runner, common):
    fs = WorkspaceFileSystem(gate.workspace, max_file_bytes=2 * 1024 * 1024)
    source = [(name, fs.read(name)) for name in ("go.mod", "go.sum")]
    checks = sorted((name, item.sha256) for name, item in source)
    if hashlib.sha256(repr(checks).encode()).hexdigest() != gate.input_hash:
        raise ValueError("Go manifest changed before the approved download")
    snapshot = gate.argv[-1].removeprefix("-modfile=")
    fs.create_directory(gate.cache, parents=True, exist_ok=True)
    staged = []
    try:
        for path, (_, item) in zip((snapshot, snapshot.removesuffix(".mod") + ".sum"), source, strict=True):
            fs.atomic_write(path, item.content, expected_exists=False)
            staged.append(path)
        return runner.run(list(gate.argv), timeout_seconds=240, sandbox_profile="workspace-write+network", **common)
    finally:
        for path in reversed(staged):
            fs.unlink(path, expected_exists=None)


_NPM_BOOTSTRAP_CONFIG = ("npm", "config", "get", "allow-git", "allow-file", "allow-directory", "allow-remote")


def _npm_bootstrap_command(install_argv):
    """Check transport restrictions in the same worker that will fetch packages.

    The offline and online sandbox backends may differ. A separate offline
    version probe would not prove that the network-enabled npm honors these
    flags. The script is host generated, all package/prefix tokens are quoted;
    the only eventual network command is the exact approved npm installer.
    """
    keys = " ".join(_NPM_BOOTSTRAP_CONFIG[3:])
    return ("sh", "-c", (
        f"config=$({shlex.join(_NPM_BOOTSTRAP_CONFIG)}) || exit 65; "
        f"for key in {keys}; do "
        'printf "%s\\n" "$config" | grep -Eq "^$key=(all|none|root)$" || '
        '{ echo "Safe generator provisioning requires npm package transport restrictions" >&2; exit 65; }; '
        "done; exec " + shlex.join(install_argv)
    ))


def _npm_bootstrap_download(gate, runner, common):
    fs = WorkspaceFileSystem(gate.workspace)
    prefix = gate.bootstrap_prefix
    if not re.fullmatch(r"\.kitt-toolchain-cache/npm/bootstrap-[a-f0-9]{32}", prefix):
        raise ValueError("Invalid generator staging directory")
    # Creation is exclusive; an existing or replaced stage cannot become a
    # source of npm project settings or package manifests.
    fs.create_directory(prefix, parents=True, exist_ok=False)
    directory = fs.absolute_lexical(prefix)
    created = directory.stat(follow_symlinks=False)
    try:
        return runner.run(list(gate.argv), timeout_seconds=240, sandbox_profile="workspace-write+network", **common)
    finally:
        if shutil.rmtree.avoids_symlink_attacks and fs.is_safe_directory(prefix):
            current = directory.stat(follow_symlinks=False)
            if (created.st_dev, created.st_ino) == (current.st_dev, current.st_ino):
                shutil.rmtree(directory)


def prepare(runtime, args, turn_id, origin, security, grant, expected_approval_id):
    """Consume one exact human grant and run provisioning then one offline gate."""
    def fail(message):
        return SafeRuntimeResult(
            False, PREPARE, error=message,
            metadata={"failure_kind": "TOOLCHAIN_CACHE_INCOMPLETE", "retry_same_command": False},
        )

    if runtime.state is None or security is None or getattr(security, "is_path_scoped", True):
        return fail("Toolchain preparation requires a durable, full-workspace principal")
    if not isinstance(args, dict) or args.get("turn_id") != turn_id or grant is None:
        return fail("Toolchain preparation requires the exact one-use dependency download approval")
    gate = candidate(runtime, {"argv": args.get("offline_argv"), "cwd": "."}, security)
    record = _cached(runtime, gate) if gate is not None else None
    if record is None or record.get("plan") != args:
        return fail("Toolchain preparation refused: the project or cache changed after approval was requested")
    registry = runtime.registry
    policy = getattr(registry, "policy", None)
    runner = getattr(registry, "process_runner", None)
    sandbox = getattr(runner, "sandbox", None)
    if policy is None or getattr(policy.autonomy, "level", None) == "read_only" or sandbox is None:
        return fail("Toolchain preparation is not allowed by the current workspace policy")
    identity = f"{security.principal_type}:{security.principal_id}"
    for argv, network in ((args["argv"], True), (args["offline_argv"], False)):
        if policy.evaluate_tool(
            "run_command", {"argv": argv, "cwd": ".", "network": network},
            origin=origin, conversation_id=runtime.conversation_id, workspace_id=runtime.workspace_id,
            executable_identity=identity,
        ) == "DENY":
            return fail("Toolchain preparation denied by workspace process policy")
    if not all(sandbox.is_strong_available(profile) for profile in ("workspace-write+network", "workspace-write")):
        return fail("A strong online and offline worker is required for Toolchain preparation")
    if not registry.approval_manager.validate_and_consume(
        grant, policy.generate_action_hash(PREPARE, args), turn_id, runtime.conversation_id,
        runtime.workspace_id, expected_approval_id=expected_approval_id,
    ):
        return fail("Toolchain preparation approval is invalid, expired or already used")

    tokens = getattr(registry, "cancellation_registry", None)
    common = {
        "cwd": ".", "require_strong_sandbox": True, "prefer_docker_toolchain": True,
        "preinstalled_toolchain_only": True,
        **({"cancellation": tokens.token(turn_id)} if tokens is not None else {}),
    }
    logger.info("toolchain preparation started turn=%s family=%s", turn_id, gate.toolchain)
    if gate.toolchain == "go":
        downloaded = _go_download(gate, runner, common)
    elif gate.step == NPM_BOOTSTRAP_STEP:
        try:
            downloaded = _npm_bootstrap_download(gate, runner, common)
        except (OSError, ValueError) as exc:
            return fail(str(exc))
    else:
        downloaded = runner.run(args["argv"], timeout_seconds=240, sandbox_profile="workspace-write+network", **common)
    logger.info("toolchain download finished turn=%s rc=%s timed_out=%s cancelled=%s",
                turn_id, downloaded.returncode, downloaded.timed_out, downloaded.cancelled)
    if not _receipt(downloaded, isolated=False) or downloaded.returncode != 0:
        output = redact((downloaded.stderr or downloaded.stdout or "").strip())[-2400:]
        return fail("Approved dependency download failed. The offline check did not run. " + output)
    refreshed = candidate(runtime, {"argv": args["offline_argv"], "cwd": "."}, security)
    if refreshed != gate:
        return fail("Project inputs changed during provisioning; the offline check did not run")
    verified = runner.run(
        args["offline_argv"], timeout_seconds=240, sandbox_profile="workspace-write", **common,
    )
    logger.info("toolchain offline verification finished turn=%s rc=%s timed_out=%s cancelled=%s",
                turn_id, verified.returncode, verified.timed_out, verified.cancelled)
    if gate.toolchain == "go" and candidate(runtime, {"argv": args["offline_argv"], "cwd": "."}, security) != gate:
        return fail("Go project inputs changed during offline validation; review the manifest and go.sum changes")
    ok = _receipt(verified, isolated=True) and verified.returncode == 0
    bootstrap = gate.step == NPM_BOOTSTRAP_STEP
    if bootstrap and ok and not WorkspaceFileSystem(gate.workspace).is_safe_directory(gate.project):
        ok = False
    raw_output = f"{verified.stderr or ''}\n{verified.stdout or ''}"
    output = redact(raw_output.strip())[-2400:]
    can_continue = False
    if _receipt(verified, isolated=True):
        failure = classify_toolchain_failure(args["offline_argv"], raw_output, network_isolated=True, returncode=verified.returncode) if not ok else None
        try:
            if failure and _dependency_blocker(failure[0]):
                artifacts = _artifact_paths(gate.cache, raw_output) if gate.toolchain == "maven" else []
                if (gate.toolchain == "maven" and artifacts
                        and set(artifacts) - set(record.get("artifacts", {}))):
                    # The previous download made progress; a later turn may
                    # request a NEW exact approval for the newly missing artifact.
                    can_continue = runtime.state.delete(gate.key)
                else:
                    updated = {
                        **record, "artifacts": _artifact_stamp(gate.workspace, artifacts),
                        "cache_generation": _cache_generation(gate),
                    }
                    runtime.state.set(gate.key, updated, ttl_seconds=86400, expected_value=record)
            else:
                runtime.state.delete(gate.key)
                # The download succeeded and the actual isolated validator
                # ran. A compiler/assertion failure is model work, not an
                # approval failure. Never continue on a missing executable,
                # timeout, cancellation, or the same unresolved cache.
                can_continue = not ok and failure is None and verified.returncode > 0
        except (ValueError, sqlite3.Error):
            pass
    receipt = {
        "source": "toolchain_recovery_gate" if gate.toolchain in {"python", "go"} or gate.step == "java.selected_tests" else "registered_project_gate",
        "step": gate.step, "argv": args["offline_argv"],
        "state": "OUTCOME_SUPPORTED" if ok else "EXERCISED" if _receipt(verified, isolated=True) else "UNOBSERVED",
    }
    if bootstrap:
        success_text = (
            f"Package prepared and the offline generator created {gate.project}. "
            "Only project scaffolding is complete; remaining implementation and validation may still be required. "
        )
        failure_text = "Package prepared, but the offline generator did not create the expected project. "
        verification = {"bootstrap_receipt": {
            "target": gate.project, "argv": args["offline_argv"],
            "state": "CREATED" if ok else "UNCONFIRMED",
        }}
    else:
        success_text = "Dependencies prepared and the offline check passed. "
        failure_text = "Dependencies were downloaded, but the offline project check failed. "
        verification = {"project_verification": receipt}
    return SafeRuntimeResult(
        ok, PREPARE, data=(success_text + output).strip() if ok else output,
        error=None if ok else failure_text + output,
        metadata={
            **verification, "returncode": verified.returncode,
            "resume_goal_after_prepare": can_continue or (bootstrap and ok),
            "timed_out": verified.timed_out, "cancelled": verified.cancelled,
            "sandbox": {
                "profile": verified.sandbox_profile, "backend": verified.sandbox_backend,
                "strong": verified.sandbox_strong, "network_isolated": verified.sandbox_network_isolated,
            },
        },
    )
