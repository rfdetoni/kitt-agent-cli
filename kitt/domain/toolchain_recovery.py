"""Recognize environment blockers and propose only bounded dependency recipes."""
from __future__ import annotations

import re
import shlex
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from kitt.domain.maven import (
    MAVEN_CACHE_DIR, is_maven_validation, maven_environment_blocker, sandbox_home_cache_blocker,
)
from kitt.domain.shell_facade import shell_command_script, unconfirmed_command_status

WORKSPACE_CACHE_DIR = ".kitt-toolchain-cache"
_MAVEN_REPOSITORY = "-Dmaven.repo.local="
_MAVEN_WARM = "org.apache.maven.plugins:maven-dependency-plugin:3.8.1:go-offline"
_PLAIN_SHELL = re.compile(r"[A-Za-z0-9_./=:@+, \t-]+")
_EXECUTABLE_PROBE = re.compile(r"(?:which|command[ \t]+-v)[ \t]+([a-zA-Z0-9_-]+)[ \t]*&&[ \t]+")
# Strip only these literal presentation suffixes for diagnostics/retry identity.
# They are not accepted by the recovery recipe parser or executed differently.
_STATUS_ECHO = re.compile(r'[ \t]*;[ \t]*echo[ \t]+(?:"EXIT:\$\?"|EXIT:\$\?|EXIT:\$\{PIPESTATUS\[0\]\})$')
_OUTPUT_TAIL = re.compile(r"[ \t]+2>&1[ \t]*\|[ \t]*tail[ \t]+(?:-[0-9]{1,4}|-n[ \t]+[0-9]{1,4})$")
_DIAGNOSTIC_TAIL = re.compile(
    r"(?:[ \t]+2>&1)?[ \t]*\|[ \t]*tail(?:[ \t]+(?:-[0-9]{1,4}|-n[ \t]+[0-9]{1,4}))?$"
)
_MAVEN_TEST = re.compile(r"-Dtest=[A-Za-z0-9_.$-]{1,160}(?:,[A-Za-z0-9_.$-]{1,160})*")
_CACHE_SEGMENTS = frozenset({
    ".mvn-local", ".kitt-maven-cache", WORKSPACE_CACHE_DIR, "node_modules", ".venv", ".m2",
})
_TERMINAL_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_EXEC_FAILURE = re.compile(
    r"(?:execvp\s+[^\s:]+:\s*(?:no such file or directory|permission denied)"
    r"|(?:^|\n)[^\r\n]{0,200}:\s*command not found(?:\r?\n|$))",
)
# Bootstrap only an explicit public registry package with a bounded numeric
# version selector (including a requested major such as @21). No tags, URLs,
# git, aliases, local paths, semver operators, or implicit latest.
_NPM_BOOTSTRAP_SPEC = re.compile(
    r"(?:(?:@[a-z0-9][a-z0-9._-]{0,50})/)?[a-z0-9][a-z0-9._-]{0,80}"
    r"@[0-9]{1,5}(?:\.[0-9]{1,5}){0,2}(?:-[a-zA-Z0-9][a-zA-Z0-9.-]{0,48})?"
)
_NPM_BOOTSTRAP_TARGET = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")
_NPM_BOOTSTRAP_FLAGS = frozenset({
    "--defaults", "--skip-git", "--skip-install", "--no-git", "--no-install",
    "--no-interactive", "--yes", "--silent",
})
_NPM_BOOTSTRAP_RESTRICTIONS = (
    "--allow-git=none", "--allow-file=none", "--allow-directory=none", "--allow-remote=none",
)
NPM_BOOTSTRAP_STEP = "node.bootstrap"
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
    "npm": {"--offline", "--offline=true", "--offline=false", "--no-offline",
            "--prefer-online", "--prefer-offline", "-s", "--silent", "--no-audit", "--no-fund"},
}
_RETRY_LITERAL_SWITCHES = {
    "maven": {"-DskipTests", "-am", "--also-make"},
    "gradle": {"--no-daemon", "--no-build-cache", "--rerun-tasks"},
    "cargo": {"--locked", "--release", "--all-targets", "--all-features"},
    "npm": {"--ignore-scripts", "-g", "--global"},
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


def _literal_command(argv: Sequence[str], *, diagnostic: bool = False) -> tuple[str, ...]:
    if not isinstance(argv, (list, tuple)) or not 1 <= len(argv) <= 32:
        return ()
    if not all(isinstance(arg, str) and 0 < len(arg) <= 1024 for arg in argv):
        return ()
    script = shell_command_script(argv)
    if script is not None:
        # Ignore only a literal output-only tail; the recovery gate runs the
        # original validator directly and obtains its real exit status.
        script = script.strip(" \t")
        if diagnostic:
            script = _DIAGNOSTIC_TAIL.sub("", _STATUS_ECHO.sub("", script))
        else:
            script = _OUTPUT_TAIL.sub("", script)
        script = re.sub(r"[ \t]+2>&1$", "", script)
        # A literal executable-presence check followed by the same executable
        # adds no side effect. Do not strip arbitrary conditional prefixes.
        probe = _EXECUTABLE_PROBE.match(script)
        if probe:
            executable = probe.group(1)
            remainder = script[probe.end():]
            if executable not in _TOOLCHAINS or remainder.split(None, 1)[:1] != [executable]:
                return ()
            script = remainder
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


def literal_validation_command(argv: Sequence[str], *, diagnostic: bool = False) -> tuple[str, tuple[str, ...]] | None:
    """Identify a bounded literal tool invocation with optional output-only tail."""
    literal = _literal_command(argv, diagnostic=diagnostic)
    if literal and (family := _TOOLCHAINS.get(_basename(literal[0]))):
        return family, literal
    return None


def environment_retry_identity(argv: Sequence[str]) -> tuple[str, ...] | None:
    """Normalize presentation flags, never semantic options, in known offline commands."""
    if not isinstance(argv, (tuple, list)) or not argv or not all(isinstance(arg, str) for arg in argv):
        return None
    command = literal_validation_command(argv, diagnostic=True)
    if command:
        family, literal = command
        if literal[0] == "npx":
            words = literal[1:]
            return ("npx", *(words[1:] if words[:1] == ("--offline",) else words))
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
        # Unknown switches may carry values. Preserve all literal arguments
        # exactly while still ignoring the proven presentation wrapper.
        return literal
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
    # A zero shell status is not a typed failure unless a real known
    # package/build command was embedded in a status-masking script.
    if returncode == 0 and unconfirmed_command_status(argv) is None:
        return None
    literal = literal_validation_command(argv, diagnostic=True)
    family = literal[0] if literal else ""
    clean = _TERMINAL_CSI.sub("", bounded).casefold()
    # npm may append a secondary log-file write failure to a genuine package
    # resolver error. The resolver diagnostic determines recovery, not logging.
    npm_resolution_missing = (
        network_isolated and family == "npm" and returncode != 127
        and _basename(literal[1][0]) in {"npm", "npx"} and "npm err" in clean
        and (
            "enotcached" in clean
            or (any(code in clean for code in ("eai_again", "enotfound"))
                and ("registry.npmjs.org" in clean or "getaddrinfo" in clean))
        )
    )
    if family == "maven" or is_maven_validation(argv, shell_command_script(argv)):
        maven = maven_environment_blocker(bounded, network_isolated=network_isolated, home=home)
        if maven and (returncode != 127 or maven[0] != "MAVEN_DEPENDENCIES_UNAVAILABLE"):
            return maven
    elif not npm_resolution_missing and (home_blocker := sandbox_home_cache_blocker(bounded, home=home)) is not None:
        return home_blocker

    if network_isolated:
        uv_runner_missing = (
            family == "python" and literal[1][:2] == ("uv", "run")
            and {"--offline", "--locked", "pytest"} <= set(literal[1][2:])
            and "failed to spawn: \x60pytest\x60" in clean and "no such file or directory" in clean
        )
        cache_missing = {
            "gradle": "no cached version" in clean and "available for offline mode" in clean,
            "npm": ("enotcached" in clean and ("npm err" in clean or "cache mode" in clean))
            or npm_resolution_missing
            or (returncode == 127 and _NPM_SCRIPT_MISSING.search(clean) is not None),
            "cargo": ("using offline mode" in clean or "in offline mode" in clean) and (
                "no matching package named" in clean or "failed to download" in clean
                or "failed to get" in clean
            ),
            "python": uv_runner_missing or (("networking was disabled" in clean or "offline mode" in clean) and (
                "not found in the cache" in clean or "not available in the cache" in clean
            )),
            "go": "module lookup disabled by goproxy=off" in clean,
            "dotnet": ("error netsdk1004" in clean or "error nu1301" in clean)
                or ("error nu1101" in clean and "unable to find package" in clean),
        }.get(family, False)
        if cache_missing:
            return (
                f"{family.upper()}_DEPENDENCIES_UNAVAILABLE",
                "Required dependencies are absent from the offline worker. Do not retry with online/cache flags "
                "inside the same network-isolated worker. Prepare them under separate approval or have "
                "an operator provision the project-specific cache.",
            )
    script = shell_command_script(argv)
    if returncode not in {0, None} and script and "${PIPESTATUS[" in script and "bad substitution" in clean:
        return (
            "SHELL_STATUS_SYNTAX_UNSUPPORTED",
            "This worker's POSIX sh does not support Bash PIPESTATUS. Run the package/build/test "
            "command alone; do not append a status echo or retry the unsupported syntax.",
        )
    if returncode == 127 or _EXEC_FAILURE.search(clean):
        return (
            "TOOLCHAIN_EXECUTABLE_UNAVAILABLE",
            "A required executable is unavailable in the active worker. Use project.probe_env "
            + ("and provision the matching toolchain as operator; " if network_isolated else
               "and install the missing CLI using the workspace package manager if available; "
               "ask the operator only for a missing base runtime; ")
            + "do not retry the unchanged command.",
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
    # Accept the exact single-project selector used by Maven; retain test selectors
    # and never accept flags that allow missing tests to be reported as success.
    if argv.count("-pl") == 1:
        index = argv.index("-pl")
        if argv[index + 1:index + 2] != (".",):
            return None
        argv = (*argv[:index], *argv[index + 2:])
    tests = tuple(arg for arg in argv[1:] if _MAVEN_TEST.fullmatch(arg))
    # Surefire's display-only setting changes report presentation, not
    # discovery or pass/fail semantics. Preserve it on the offline replay.
    display = tuple(arg for arg in argv[1:] if arg in {
        "-Dsurefire.useFile=false", "-Dsurefire.useFile=true",
    })
    if len(display) > 1:
        return None
    if len(tests) > 1:
        return None
    phases = [arg for arg in argv[1:] if arg in {"test", "compile"}]
    repo_flags = [arg for arg in argv[1:] if arg.startswith(_MAVEN_REPOSITORY)]
    skip = "-DskipTests" in argv[1:]
    if len(phases) != 1 or len(repo_flags) > 1 or argv[1:].count("-DskipTests") > 1:
        return None
    phase = phases[0]
    cache = repo_flags[0].removeprefix(_MAVEN_REPOSITORY) if repo_flags else f"{MAVEN_CACHE_DIR}/repository"
    if ((phase == "test" and skip) or (phase != "test" and (tests or display))
            or cache not in {f"{MAVEN_CACHE_DIR}/repository", ".mvn-local/repo"}):
        return None
    if set(argv[1:]) - {
        phase, *repo_flags, *tests, *display, "-DskipTests", "-o", "--offline", "-q", "--quiet", "-B", "--batch-mode", "-ntp", "--no-transfer-progress",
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
        (offline_tool, "-o", "-q", repo, *tests, *display, *(("-DskipTests",) if skip else ()), phase),
        tuple(required), "java.selected_tests" if tests else "java.tests" if phase == "test" else "java.compile",
    )


def _npm_bootstrap_recipe(argv: tuple[str, ...], is_regular: Callable[[str], bool]) -> RecoveryRecipe | None:
    if not argv or argv[0] != "npx":
        return None
    words = argv[1:]
    if words[:1] == ("--offline",):
        words = words[1:]
    if len(words) < 3 or words[0] not in {"-y", "--yes"} or not _NPM_BOOTSTRAP_SPEC.fullmatch(words[1]):
        return None
    yes, package, *arguments = words
    if arguments[:1] == ["new"]:
        arguments = arguments[1:]
    elif not package.rsplit("@", 1)[0].rsplit("/", 1)[-1].startswith("create-"):
        return None
    if (
        not arguments or not _NPM_BOOTSTRAP_TARGET.fullmatch(arguments[0])
        or ".." in arguments[0] or set(arguments[1:]) - _NPM_BOOTSTRAP_FLAGS
    ):
        return None
    target = arguments[0]
    # The root must not already select a package manager project; an absent
    # manifest is normal for a generator. Directories/symlinks are rejected
    # by the runtime's anchored target probe.
    if any(is_regular(path) for path in (
        "package.json", "package-lock.json", "npm-shrinkwrap.json", ".npmrc",
        "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb", "node_modules", target,
    )):
        return None
    return RecoveryRecipe(
        "npm", target, f"{WORKSPACE_CACHE_DIR}/npm",
        ("npm", "install", "--ignore-scripts", "--no-audit", "--no-fund", "--no-save",
         "--package-lock=false", "--registry=https://registry.npmjs.org",
         "--fetch-retries=0", *_NPM_BOOTSTRAP_RESTRICTIONS, package),
        ("npx", "--offline", yes, package, *words[2:]), (), NPM_BOOTSTRAP_STEP,
    )


def _npm_recipe(argv: tuple[str, ...], is_regular: Callable[[str], bool]) -> RecoveryRecipe | None:
    if argv[0] == "npx":
        return _npm_bootstrap_recipe(argv, is_regular)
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


def _go_recipe(argv: tuple[str, ...], is_regular: Callable[[str], bool]) -> RecoveryRecipe | None:
    # All-packages validation only. No source selectors, generated flags,
    # local replacements, vendor mode or workspace-wide downloads.
    if argv[0] != "go" or argv[1:] not in {
        ("test", "./..."), ("vet", "./..."),
        ("test", "-mod=readonly", "./..."), ("vet", "-mod=readonly", "./..."),
    }:
        return None
    required = ("go.mod", "go.sum")
    if not all(is_regular(path) for path in required) or any(
        is_regular(path) for path in ("go.work", "go.work.sum", "vendor/modules.txt")
    ):
        return None
    step = argv[1]
    return RecoveryRecipe(
        "go", "go.mod", f"{WORKSPACE_CACHE_DIR}/go/modules",
        ("go", "mod", "download"),
        ("go", step, "-mod=readonly", "./..."), required,
        "go.tests" if step == "test" else "go.vet",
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
    select = {"maven": _maven_recipe, "npm": _npm_recipe, "cargo": _cargo_recipe, "python": _python_recipe, "go": _go_recipe}.get(family)
    return select(literal, is_regular) if select is not None else None


def manual_cache_mutation(argv: Sequence[str]) -> bool:
    """Prevent literal file-copy/rename shortcuts into dependency caches.

    This is a correctness guard for model-generated commands, not a sandbox.
    Package managers remain responsible for cache writes and integrity.
    """
    script = shell_command_script(argv)
    if script is None:
        segments = [list(argv)]
    else:
        if any(marker in script for marker in ("<<", "\n", "\r")):
            return False
        try:
            lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            segments, segment = [], []
            for word in lexer:
                if word in {";", "&&", "||", "|", "&"}:
                    segments.append(segment)
                    segment = []
                else:
                    segment.append(word)
            segments.append(segment)
        except ValueError:
            return False
    for words in segments:
        if len(words) < 3 or _basename(words[0]) not in {"cp", "mv", "ln", "install"}:
            continue
        stop = next((i for i, word in enumerate(words) if word in {">", ">>", "<", ">&"}), len(words))
        paths = [word for word in words[1:stop] if not word.startswith("-")]
        if stop != len(words) and paths and paths[-1] in {"0", "1", "2"}:
            paths.pop()
        # Be conservative about literal dependency artifacts, without denying
        # ordinary project source edits or package-manager operations.
        if len(paths) >= 2 and any(
            part.casefold() in _CACHE_SEGMENTS for part in paths[-1].replace("\\", "/").split("/")
        ):
            return True
    return False
