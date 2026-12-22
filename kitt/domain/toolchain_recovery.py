"""Recognize environment blockers and propose only bounded dependency recipes."""
from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from kitt.domain.maven import (
    MAVEN_CACHE_DIR, is_maven_validation, maven_environment_blocker, sandbox_home_cache_blocker,
)
from kitt.domain.shell_facade import shell_command_script

WORKSPACE_CACHE_DIR = ".kitt-toolchain-cache"
_MAVEN_REPOSITORY = "-Dmaven.repo.local="
_MAVEN_WARM = "org.apache.maven.plugins:maven-dependency-plugin:3.8.1:go-offline"
_PLAIN_SHELL = re.compile(r"[A-Za-z0-9_./=:@+, \t-]+")
_TERMINAL_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_EXEC_FAILURE = re.compile(
    r"(?:execvp\s+[^\s:]+:\s*(?:no such file or directory|permission denied)"
    r"|(?:^|\n)[^\r\n]{0,200}:\s*command not found(?:\r?\n|$))",
)
_NPM_SCRIPT_MISSING = re.compile(
    r"(?:^|\n)(?:/bin/)?sh(?:: \d+)?: "
    r"(?:tsc|vue-tsc|vite|vitest|jest|tsx|webpack|next|ng|mocha|svelte-check): not found(?:\r?\n|$)",
)
_TOOLCHAINS = {
    "mvn": "maven", "mvnw": "maven", "gradle": "gradle", "gradlew": "gradle",
    "npm": "npm", "npx": "npm", "pnpm": "node", "yarn": "node", "bun": "node",
    "cargo": "cargo", "rustc": "cargo", "uv": "python", "pip": "python",
    "pip3": "python", "python": "python", "python3": "python", "pytest": "python",
    "go": "go", "dotnet": "dotnet", "composer": "php", "bundle": "ruby",
}
_RETRY_PRESENTATION_FLAGS = {
    "maven": {"-o", "--offline", "-q", "--quiet", "-B", "--batch-mode", "-ntp", "--no-transfer-progress"},
    "gradle": {"--offline", "-q", "--quiet", "--console=plain"},
    "cargo": {"--offline", "-q", "--quiet"},
    "npm": {"--offline", "-s", "--silent"},
}
_RETRY_LITERAL_SWITCHES = {
    "maven": {"-DskipTests", "-am", "--also-make"},
    "gradle": {"--no-daemon", "--no-build-cache", "--rerun-tasks"},
    "cargo": {"--locked", "--release", "--all-targets", "--all-features"},
    "npm": {"--ignore-scripts"},
}


@dataclass(frozen=True)
class RecoveryRecipe:
    toolchain: str
    project: str
    cache: str
    argv: tuple[str, ...]
    offline_argv: tuple[str, ...]
    required_files: tuple[str, ...]
    step: str


def _literal_command(argv: Sequence[str]) -> tuple[str, ...]:
    if not isinstance(argv, (list, tuple)) or not 1 <= len(argv) <= 32:
        return ()
    if not all(isinstance(arg, str) and 0 < len(arg) <= 1024 for arg in argv):
        return ()
    script = shell_command_script(argv)
    if script is not None:
        # A trailing status-preserving stderr redirect is safe, unlike a shell
        # pipeline, expansion, directory change, env assignment or sequence.
        script = re.sub(r"[ \t]+2>&1$", "", script.strip(" \t"))
        if not _PLAIN_SHELL.fullmatch(script):
            return ()
        argv = script.split()
    if not 1 <= len(argv) <= 32 or not all(
        len(arg) <= 256 and _PLAIN_SHELL.fullmatch(arg) and not any(c.isspace() for c in arg)
        for arg in argv
    ):
        return ()
    return tuple(argv)


def _basename(executable: str) -> str:
    return executable.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".cmd").removesuffix(".exe")


def literal_validation_command(argv: Sequence[str]) -> tuple[str, tuple[str, ...]] | None:
    """Identify a bounded literal tool invocation, never reconstruct shell code."""
    literal = _literal_command(argv)
    if literal and (family := _TOOLCHAINS.get(_basename(literal[0]))):
        return family, literal
    return None


def environment_retry_identity(argv: Sequence[str]) -> tuple[str, ...] | None:
    """Normalize presentation flags, never semantic options, in known offline commands."""
    if not isinstance(argv, (tuple, list)) or not argv or not all(isinstance(arg, str) for arg in argv):
        return None
    command = literal_validation_command(argv)
    if command:
        family, literal = command
        ignored = _RETRY_PRESENTATION_FLAGS.get(family)
        if ignored:
            switches = ignored | _RETRY_LITERAL_SWITCHES[family]
            # An unknown option can take the next token as its value. In that
            # case, keep the exact original command instead of stripping it.
            boundary = literal.index("--") if "--" in literal else len(literal)
            if all(not arg.startswith("-") or arg in switches or "=" in arg for arg in literal[1:boundary]):
                return (
                    literal[0], *(arg for arg in literal[1:boundary] if arg not in ignored), *literal[boundary:],
                )
    return tuple(argv)


def environment_identity(
    argv: Sequence[str], cwd: str, network: bool = False,
) -> tuple[str, bool, tuple[str, ...]] | None:
    """Include worker scope in the key; only normalize offline invocations."""
    identity = environment_retry_identity(argv)
    if identity is not None:
        return cwd, network, tuple(argv) if network else identity
    return None


def classify_toolchain_failure(
    argv: Sequence[str], output: str, *, network_isolated: bool,
    home: str = "", returncode: int | None = None,
) -> tuple[str, str] | None:
    """Return remediation for failed execution, not authorization for any command."""
    bounded = output if len(output) <= 32768 else output[:16384] + "\n" + output[-16384:]
    literal = literal_validation_command(argv)
    family = literal[0] if literal else ""
    if family == "maven" or is_maven_validation(argv, shell_command_script(argv)):
        maven = maven_environment_blocker(bounded, network_isolated=network_isolated, home=home)
        if maven and (returncode != 127 or maven[0] != "MAVEN_DEPENDENCIES_UNAVAILABLE"):
            return maven
    elif (home_blocker := sandbox_home_cache_blocker(bounded, home=home)) is not None:
        return home_blocker

    clean = _TERMINAL_CSI.sub("", bounded).casefold()
    if network_isolated:
        uv_runner_missing = (
            family == "python" and literal[1][:2] == ("uv", "run")
            and {"--offline", "--locked", "pytest"} <= set(literal[1][2:])
            and "failed to spawn: \x60pytest\x60" in clean and "no such file or directory" in clean
        )
        cache_missing = {
            "gradle": "no cached version" in clean and "available for offline mode" in clean,
            "npm": ("enotcached" in clean and ("npm err" in clean or "cache mode" in clean))
            or (returncode == 127 and _NPM_SCRIPT_MISSING.search(clean) is not None),
            "cargo": ("using offline mode" in clean or "in offline mode" in clean) and (
                "no matching package named" in clean or "failed to download" in clean
                or "failed to get" in clean
            ),
            "python": uv_runner_missing or (("networking was disabled" in clean or "offline mode" in clean) and (
                "not found in the cache" in clean or "not available in the cache" in clean
            )),
            "go": "module lookup disabled by goproxy=off" in clean,
        }.get(family, False)
        if cache_missing:
            return (
                f"{family.upper()}_DEPENDENCIES_UNAVAILABLE",
                "Required dependencies are absent from the offline worker. Prepare them only under "
                "separate approval or have an operator provision the project-specific cache.",
            )
    if returncode == 127 or _EXEC_FAILURE.search(clean):
        return (
            "TOOLCHAIN_EXECUTABLE_UNAVAILABLE",
            "A required executable is unavailable in the active worker. Use project.probe_env "
            "and provision the matching toolchain as operator; do not retry the unchanged command.",
        )
    if network_isolated:
        if any(phrase in clean for phrase in (
            "could not resolve host:", "temporary failure in name resolution", "network is unreachable",
            "name or service not known", "networking was disabled",
        )):
            return (
                "TOOLCHAIN_OFFLINE_RESOLUTION_UNAVAILABLE",
                "The worker cannot resolve a dependency while isolated. Inspect project.probe_env "
                "and the declared lockfiles; do not enable network or retry unchanged implicitly.",
            )
    return None


def _maven_recipe(argv: tuple[str, ...], is_regular: Callable[[str], bool]) -> RecoveryRecipe | None:
    if argv[0] not in {"mvn", "mvnw", "./mvnw"}:
        return None
    phases = [arg for arg in argv[1:] if arg in {"test", "compile"}]
    repo_flags = [arg for arg in argv[1:] if arg.startswith(_MAVEN_REPOSITORY)]
    skip = "-DskipTests" in argv[1:]
    if len(phases) != 1 or len(repo_flags) > 1 or argv[1:].count("-DskipTests") > 1:
        return None
    phase = phases[0]
    cache = repo_flags[0].removeprefix(_MAVEN_REPOSITORY) if repo_flags else f"{MAVEN_CACHE_DIR}/repository"
    if phase == "test" and skip or cache not in {f"{MAVEN_CACHE_DIR}/repository", ".mvn-local/repo"}:
        return None
    if set(argv[1:]) - {
        phase, *repo_flags, "-DskipTests", "-o", "--offline", "-q", "--quiet", "-B", "--batch-mode", "-ntp",
    }:
        return None
    project = "pom.xml"
    if not is_regular(project) or any(is_regular(path) for path in (
        ".mvn/extensions.xml", ".mvn/jvm.config", ".mvn/maven.config",
    )):
        return None
    required = [project]
    offline_tool = "mvn"
    if argv[0] != "mvn" and is_regular("mvnw"):
        offline_tool = "./mvnw"
        required.append("mvnw")
        if is_regular(".mvn/wrapper/maven-wrapper.properties"):
            required.append(".mvn/wrapper/maven-wrapper.properties")
    repo = _MAVEN_REPOSITORY + cache
    return RecoveryRecipe(
        "maven", project, cache, ("mvn", "-B", "-ntp", repo, _MAVEN_WARM),
        (offline_tool, "-o", "-q", repo, *(("-DskipTests",) if skip else ()), phase),
        tuple(required), "java.tests" if phase == "test" else "java.compile",
    )


def _npm_recipe(argv: tuple[str, ...], is_regular: Callable[[str], bool]) -> RecoveryRecipe | None:
    words = tuple(arg for arg in argv[1:] if arg not in {"--offline", "--silent", "-s"})
    if argv[0] != "npm" or words not in {("test",), ("run", "test"), ("run", "build")}:
        return None
    if not is_regular("package.json") or any(is_regular(path) for path in (
        ".npmrc", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb",
    )):
        return None
    lock = next((name for name in ("npm-shrinkwrap.json", "package-lock.json") if is_regular(name)), None)
    if lock is None:
        return None
    step = words[-1]
    return RecoveryRecipe(
        "npm", "package.json", f"{WORKSPACE_CACHE_DIR}/npm",
        ("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"),
        ("npm", "run", "-s", step), ("package.json", lock), f"node.{step}",
    )


def _cargo_recipe(argv: tuple[str, ...], is_regular: Callable[[str], bool]) -> RecoveryRecipe | None:
    words = tuple(arg for arg in argv[1:] if arg not in {"--offline", "--locked", "--quiet", "-q"})
    if argv[0] != "cargo" or words not in {("check",), ("test",)}:
        return None
    required = ["Cargo.toml", "Cargo.lock"]
    if not all(is_regular(path) for path in required) or any(
        is_regular(path) for path in (".cargo/config.toml", ".cargo/config")
    ):
        return None
    required.extend(path for path in ("rust-toolchain.toml", "rust-toolchain") if is_regular(path))
    step = words[0]
    return RecoveryRecipe(
        "cargo", "Cargo.toml", f"{WORKSPACE_CACHE_DIR}/cargo", ("cargo", "fetch", "--locked"),
        ("cargo", step, "--offline", "--locked", "--quiet"), tuple(required),
        "rust.tests" if step == "test" else "rust.check",
    )


def _python_recipe(argv: tuple[str, ...], is_regular: Callable[[str], bool]) -> RecoveryRecipe | None:
    if argv[:2] != ("uv", "run") or "pytest" not in argv[2:]:
        return None
    runner = argv.index("pytest", 2)
    switches = argv[2:runner]
    test_flags = argv[runner + 1:]
    if (
        not {"--locked", "--offline"} <= set(switches)
        or set(switches) - {"--locked", "--offline", "--no-sync", "--no-python-downloads"}
        or test_flags not in {(), ("-q",), ("--quiet",)}
    ):
        return None
    required = ["pyproject.toml", "uv.lock"]
    if not all(is_regular(path) for path in required) or is_regular("uv.toml"):
        return None
    if is_regular(".python-version"):
        required.append(".python-version")
    return RecoveryRecipe(
        "python", "pyproject.toml", f"{WORKSPACE_CACHE_DIR}/python/uv",
        ("uv", "sync", "--locked", "--no-build", "--no-install-project", "--no-python-downloads"),
        ("uv", "run", "--offline", "--locked", "--no-sync", "--no-python-downloads", "pytest", *test_flags),
        tuple(required), "python.tests",
    )


def recovery_recipe(argv: Sequence[str], *, is_regular: Callable[[str], bool]) -> RecoveryRecipe | None:
    """Choose a host-owned dependency preparation using an anchored regular-file probe.

    The caller validates the cwd/cache, binds these files and the entire recipe
    into a one-use approval, and treats unsupported setups as blockers. A probe
    must return false for absence and raise for unsafe links or special files.
    """
    command = literal_validation_command(argv)
    if command is None:
        return None
    family, literal = command
    select = {"maven": _maven_recipe, "npm": _npm_recipe, "cargo": _cargo_recipe, "python": _python_recipe}.get(family)
    return select(literal, is_regular) if select is not None else None
