from __future__ import annotations

import pytest

from kitt.domain.toolchain_recovery import (
    classify_toolchain_failure, environment_identity, environment_retry_identity, recovery_recipe,
)


def _recipe(argv, *files):
    return recovery_recipe(argv, is_regular=set(files).__contains__)


def test_maven_exact_online_goal_and_offline_cache_identity():
    original = ["sh", "-c", "mvnw -o -Dmaven.repo.local=.mvn-local/repo -DskipTests compile 2>&1"]
    recipe = _recipe(original, "pom.xml")
    assert recipe.project == "pom.xml" and recipe.cache == ".mvn-local/repo"
    assert recipe.argv == (
        "mvn", "-B", "-ntp", "-Dmaven.repo.local=.mvn-local/repo",
        "org.apache.maven.plugins:maven-dependency-plugin:3.8.1:go-offline",
    )
    assert recipe.offline_argv == (
        "mvn", "-o", "-q", "-Dmaven.repo.local=.mvn-local/repo", "-DskipTests", "compile",
    )
    assert _recipe(recipe.offline_argv, "pom.xml") == recipe

    wrapper = _recipe(original, "pom.xml", "mvnw", ".mvn/wrapper/maven-wrapper.properties")
    assert wrapper.argv[0] == "mvn"
    assert wrapper.offline_argv[0] == "./mvnw"
    assert wrapper.required_files == ("pom.xml", "mvnw", ".mvn/wrapper/maven-wrapper.properties")


@pytest.mark.parametrize("argv", (
    ["sh", "-c", "mvn -o test && echo pass"],
    ["sh", "-c", "mvn -o test\n"],
    ["sh", "-c", "MAVEN_OPTS=-X test"],
    ["sh", "-c", "mvn -o test $(echo x)"],
    ["mvn", "-Dmaven.repo.local=../host-cache", "test"],
    ["mvn", "-Dmaven.repo.local=/elsewhere", "test"],
    ["mvn", "-o", "-f", "other.xml", "test"],
    ["mvn", "-o", "test", "-DskipTests"],
    ["mvn", "-o", "test", "--fail-never"],
    ["./tools/mvn", "-o", "test"],
))
def test_no_recovery_for_arbitrary_shell_maven_flags_or_scope(argv):
    assert _recipe(argv, "pom.xml") is None


def test_npm_and_cargo_require_lockfiles_and_do_not_run_online_test_scripts():
    npm = ["npm", "run", "-s", "build"]
    assert _recipe(npm, "package.json") is None
    assert _recipe(npm, "package.json", "package-lock.json", ".npmrc") is None
    assert _recipe(npm, "package.json", "package-lock.json", "yarn.lock") is None
    ready = _recipe(npm, "package.json", "package-lock.json")
    assert ready.argv == ("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund")
    assert ready.offline_argv == tuple(npm)
    assert ready.required_files == ("package.json", "package-lock.json")

    cargo = ["cargo", "test", "--offline", "-q"]
    assert _recipe(cargo, "Cargo.toml") is None
    assert _recipe(cargo, "Cargo.toml", "Cargo.lock", ".cargo/config.toml") is None
    ready = _recipe(cargo, "Cargo.toml", "Cargo.lock", "rust-toolchain.toml")
    assert ready.argv == ("cargo", "fetch", "--locked")
    assert ready.offline_argv == ("cargo", "test", "--offline", "--locked", "--quiet")
    assert ready.required_files == ("Cargo.toml", "Cargo.lock", "rust-toolchain.toml")


def test_python_recipe_is_locked_to_existing_interpreter_and_wheel_only():
    argv = ["uv", "run", "--locked", "--offline", "pytest", "-q"]
    recipe = _recipe(argv, "pyproject.toml", "uv.lock", ".python-version")
    assert recipe.cache == ".kitt-toolchain-cache/python/uv"
    assert recipe.argv == ("uv", "sync", "--locked", "--no-build", "--no-install-project", "--no-python-downloads")
    assert recipe.offline_argv == (
        "uv", "run", "--offline", "--locked", "--no-sync", "--no-python-downloads", "pytest", "-q",
    )
    assert _recipe(recipe.offline_argv, *recipe.required_files) == recipe
    assert _recipe(argv, "pyproject.toml") is None
    assert _recipe(argv + ["--override-ini", "foo=bar"], "pyproject.toml", "uv.lock") is None
    assert _recipe(argv, "pyproject.toml", "uv.lock", "uv.toml") is None


def test_equivalent_offline_retry_identity_preserves_command_and_worker_scope():
    first = ["sh", "-c", "mvn -o -q -DskipTests compile 2>&1"]
    equivalent = ["mvn", "--offline", "-DskipTests", "compile"]
    assert environment_identity(first, "app") == environment_identity(equivalent, "app")
    assert environment_identity(first, "app") != environment_identity(equivalent, "another-app")
    assert environment_identity(first, "app") != environment_identity(equivalent, "app", network=True)
    assert environment_retry_identity(equivalent) != environment_retry_identity(["mvn", "--offline", "compile"])
    assert environment_retry_identity(["mvn", "-o", "test"]) != environment_retry_identity(["mvn", "--offline", "compile"])
    assert environment_retry_identity(["cargo", "test", "--", "-q"])[-2:] == ("--", "-q")
    unknown = ["gradle", "--project-dir", "-q", "check"]
    assert environment_retry_identity(unknown) == tuple(unknown)
    compound = ["sh", "-c", "mvn --offline compile | head"]
    assert environment_retry_identity(compound) == tuple(compound)


@pytest.mark.parametrize(("argv", "output", "returncode", "failure_kind"), (
    (["mvn", "-o", "test"], "Could not resolve library in offline mode", 1, "MAVEN_DEPENDENCIES_UNAVAILABLE"),
    (["gradle", "--offline", "test"], "No cached version of abc available for offline mode.", 1,
     "GRADLE_DEPENDENCIES_UNAVAILABLE"),
    (["npm", "test"], "npm error code ENOTCACHED", 1, "NPM_DEPENDENCIES_UNAVAILABLE"),
    (["npm", "run", "-s", "test"], "sh: 1: vitest: not found\n", 127, "NPM_DEPENDENCIES_UNAVAILABLE"),
    (["sh", "-c", "npm test"], "sh: 1: npm: not found\n", 127, "TOOLCHAIN_EXECUTABLE_UNAVAILABLE"),
    (["cargo", "test", "-q", "--offline"], "no matching package named foo found; you are using offline mode", 101,
     "CARGO_DEPENDENCIES_UNAVAILABLE"),
    (["uv", "run", "pytest"], "The wheel was not found in the cache and networking was disabled.", 2,
     "PYTHON_DEPENDENCIES_UNAVAILABLE"),
    (["uv", "run", "--offline", "--locked", "--no-sync", "pytest"],
     "error: Failed to spawn: \x60pytest\x60\n  Caused by: No such file or directory (os error 2)", 2,
     "PYTHON_DEPENDENCIES_UNAVAILABLE"),
    (["unknown-compiler", "--test"], "", 127, "TOOLCHAIN_EXECUTABLE_UNAVAILABLE"),
    (["go", "test", "./..."], "dial tcp: network is unreachable", 1, "TOOLCHAIN_OFFLINE_RESOLUTION_UNAVAILABLE"),
    (["go", "test", "./..."], "module lookup disabled by GOPROXY=off", 1, "GO_DEPENDENCIES_UNAVAILABLE"),
))
def test_real_environment_signatures_are_distinct_from_build_failures(argv, output, returncode, failure_kind):
    classification = classify_toolchain_failure(
        argv, output, network_isolated=True, returncode=returncode,
    )
    assert classification and classification[0] == failure_kind


def test_unsupported_project_or_offline_keyword_cannot_enable_online_replay():
    assert _recipe(["gradle", "--offline", "test"], "gradle.lockfile") is None
    assert _recipe(["go", "test", "./..."], "go.mod", "go.sum") is None
    assert _recipe(["python3", "-m", "pytest"], "pyproject.toml") is None
    assert _recipe(["mvn", "-o", "test"], "pom.xml", ".mvn/extensions.xml") is None
    assert classify_toolchain_failure(
        ["go", "test", "./..."], "test failure: output unexpectedly mentions offline mode",
        network_isolated=True, returncode=1,
    ) is None
    assert classify_toolchain_failure(
        ["cargo", "test"], "no matching package named foo found; you are using offline mode",
        network_isolated=False, returncode=101,
    ) is None


def test_exact_output_tail_uses_real_validator_and_retains_test_selection():
    checker = _recipe(
        ["sh", "-c", "mvn test -Dtest=CnpjValidatorTest -pl . -Dmaven.repo.local=.mvn-local/repo -q 2>&1 | tail -30"],
        "pom.xml",
    )
    assert checker.offline_argv == (
        "mvn", "-o", "-q", "-Dmaven.repo.local=.mvn-local/repo", "-Dtest=CnpjValidatorTest", "test",
    )
    assert checker.step == "java.selected_tests"
    assert _recipe(checker.offline_argv, "pom.xml") == checker
    for unsafe in ("| tee output", "2>&1 | tail -30; touch marker", "2>&1 | tail -30 > output"):
        assert _recipe(["sh", "-c", f"mvn test {unsafe}"], "pom.xml") is None
    assert _recipe(["mvn", "test", "-DfailIfNoTests=false"], "pom.xml") is None
    assert _recipe(["mvn", "test", "-pl", "other"], "pom.xml") is None
    assert _recipe(["sh", "-c", "cargo test --locked 2>&1 | tail -30"], "Cargo.toml", "Cargo.lock")


def test_literal_manual_cache_corruption_not_ordinary_work():
    from kitt.domain.toolchain_recovery import manual_cache_mutation

    script = (
        "mkdir -p .mvn-local/repo/g/b/3 && cp .mvn-local/repo/g/a/3/a.jar "
        ".mvn-local/repo/g/b/3/b.jar && cp .mvn-local/repo/g/a/3/a.pom "
        ".mvn-local/repo/g/b/3/b.pom 2>/dev/null; ls .mvn-local/repo/g/b/3"
    )
    assert manual_cache_mutation(["sh", "-c", script])
    assert manual_cache_mutation(["cp", "bad.whl", ".kitt-toolchain-cache/python/uv/fake.whl"])
    assert manual_cache_mutation(["mv", "bad", "node_modules/lib/main.js"])
    assert not manual_cache_mutation(["cp", "src/a", "src/b"])
    assert not manual_cache_mutation(["sh", "-c", "cat .mvn-local/repo/g/b/3/b.pom"])
    assert not manual_cache_mutation(["mvn", "test", "-Dmaven.repo.local=.mvn-local/repo"])


@pytest.mark.parametrize("probe", ("which mvn && ", "command -v mvn && ", ""))
def test_log_command_is_recovered_without_losing_surefire_or_test_selector(probe):
    argv = ["sh", "-c", f"{probe}mvn test -Dtest=CnpjValidatorTest -Dsurefire.useFile=false 2>&1 | tail -40"]
    recipe = _recipe(argv, "pom.xml")
    assert recipe.offline_argv == (
        "mvn", "-o", "-q", "-Dmaven.repo.local=.kitt-maven-cache/repository",
        "-Dtest=CnpjValidatorTest", "-Dsurefire.useFile=false", "test",
    )
    assert _recipe(recipe.offline_argv, "pom.xml") == recipe
    assert environment_retry_identity(argv) == ("mvn", "test", "-Dtest=CnpjValidatorTest", "-Dsurefire.useFile=false")
    assert _recipe(["sh", "-c", "which java && mvn test"], "pom.xml") is None
    assert _recipe(["sh", "-c", "which mvn && mvn test && echo ok"], "pom.xml") is None
    assert _recipe(["mvn", "test", "-Dsurefire.useFile=false", "-Dsurefire.useFile=true"], "pom.xml") is None


@pytest.mark.parametrize(("exe", "args", "files"), (
    ("cargo", "test --locked", ("Cargo.toml", "Cargo.lock")),
    ("npm", "run test", ("package.json", "package-lock.json")),
    ("uv", "run --locked --offline pytest", ("pyproject.toml", "uv.lock")),
))
def test_same_executable_probe_is_language_agnostic(exe, args, files):
    assert _recipe(["sh", "-c", f"which {exe} && {exe} {args} 2>&1 | tail -30"], *files) == _recipe(
        [exe, *args.split()], *files,
    )
