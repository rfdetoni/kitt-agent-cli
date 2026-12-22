from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import List, Optional

from kitt.security.workspace_fs import WorkspaceFileSystem


@dataclass(frozen=True)
class VerificationStep:
    name: str
    argv: list[str]
    timeout_seconds: int = 120
    kind: str = "test"
    scope: str = "workspace"


class BuildDetector:
    """Detect project toolchains and plan bounded deterministic verification."""

    def __init__(self, root_dir: str = ".", *, repository_index=None):
        self.root_path = Path(root_dir).resolve()
        self.repository_index = repository_index

    def _relevant(self, target_files: List[str], suffixes: set[str], manifests: set[str]) -> bool:
        if not target_files:
            return False
        for raw in target_files:
            path = Path(raw)
            if path.suffix.casefold() in suffixes or path.name in manifests:
                return True
            directory = (self.root_path / path).resolve()
            if (
                directory.is_relative_to(self.root_path)
                and directory.is_dir()
                and any((self.root_path / name).is_file() for name in manifests)
            ):
                return True
        return False

    @staticmethod
    def ruff_executable() -> str | None:
        """Find the linter bundled with KITT even when its venv is absent from PATH."""
        name = "ruff.exe" if os.name == "nt" else "ruff"
        bundled = Path(sys.executable).with_name(name)
        if bundled.is_file() and os.access(bundled, os.X_OK):
            return str(bundled)
        return shutil.which("ruff")

    def _python_targeted(self, target_files: List[str], *, impact: bool = False) -> list[VerificationStep]:
        """Find real test files, including siblings outside a tests/ package.

        Host verification must never report PASS from a model's claimed local
        test execution. These commands still run only via governed process.run.
        """
        fs = WorkspaceFileSystem(self.root_path)
        paired: set[str] = set()

        def add_candidate(candidate):
            raw = str(candidate).replace("\\", "/")
            if raw.startswith("-") or PureWindowsPath(raw).drive or any(c in raw for c in ":\x00\r\n"):
                return
            try:
                # Reject every symlink/reparse component and nonregular file.
                paired.add(fs.stat_regular(raw).rel_path)
            except (OSError, ValueError):
                pass

        for raw in target_files:
            path = Path(raw)
            if path.is_absolute():
                if not path.is_relative_to(self.root_path):
                    continue
                path = path.relative_to(self.root_path)
            if path.suffix.casefold() != ".py":
                continue
            if self._python_test_file(path):
                add_candidate(path)
            add_candidate(path.parent / f"test_{path.stem}.py")
            add_candidate(Path("tests") / f"test_{path.stem}.py")
        pytest_available = importlib.util.find_spec("pytest") is not None
        index = self.repository_index
        if (impact and pytest_available and getattr(index, "root_path", None) == self.root_path
                and all(Path(path).suffix.casefold() == ".py" and not self._python_test_config(path)
                        for path in target_files)):
            try:
                dependents = index.impact_dependents(target_files)
                graph_tests = [path for path in dependents or () if self._python_test_file(Path(path))]
                if len(graph_tests) <= 24:
                    for candidate in graph_tests:
                        add_candidate(candidate)
            except (OSError, ValueError, sqlite3.Error):
                pass
        if not paired:
            return []
        matched = sorted(paired)
        if pytest_available:
            argv = ["python3", "-m", "pytest", "-q", *matched]
        else:
            # stdlib unittest remains available in air-gapped/guest Python.
            # A single match uses an exact pattern; multiple matches use a
            # bounded discovery rooted at their common directory (or cwd).
            parents = {Path(name).parent for name in matched}
            common = next(iter(parents)) if len(parents) == 1 else Path(".")
            pattern = Path(matched[0]).name if len(matched) == 1 else "test_*.py"
            argv = ["python3", "-m", "unittest", "discover",
                    "-s", str(common), "-p", pattern, "-v"]
        return [
            VerificationStep(
                "python.targeted-tests", argv, 120, scope="paths"
            )
        ]

    @staticmethod
    def _python_test_file(path: Path) -> bool:
        return path.suffix.casefold() == ".py" and (
            path.stem.startswith("test_") or path.stem.endswith("_test")
        )

    @staticmethod
    def _python_test_config(path: str) -> bool:
        return Path(path).name in {"conftest.py", "setup.py", "__init__.py"}

    def _project_marker(self, name: str) -> bool:
        path = self.root_path / name
        return not path.is_symlink() and path.is_file()

    def maven_steps(self) -> tuple[VerificationStep, ...]:
        if not self._project_marker("pom.xml"):
            return ()
        mvn = "./mvnw" if self._project_marker("mvnw") else "mvn"
        return (
            VerificationStep("java.compile", [mvn, "-o", "-q", "-DskipTests", "compile"], 180, "compile"),
            VerificationStep("java.tests", [mvn, "-o", "-q", "test"], 240),
        )

    def _gradle_steps(self) -> tuple[VerificationStep, ...]:
        gradle = "./gradlew" if self._project_marker("gradlew") else "gradle"
        return (
            VerificationStep("jvm.compile", [gradle, "--offline", "classes"], 180, "compile"),
            VerificationStep("jvm.check", [gradle, "--offline", "check"], 240),
        )

    @staticmethod
    def _cargo_steps() -> tuple[VerificationStep, ...]:
        return (
            VerificationStep("rust.check", ["cargo", "check", "--offline", "--quiet"], 180, "compile"),
            VerificationStep("rust.tests", ["cargo", "test", "--offline", "--quiet"], 240),
        )

    def project_steps(self) -> dict[str, tuple[VerificationStep, ...]]:
        """Registered direct gates; shell text, cwd and network never come from the model."""
        plans = {}
        if maven := self.maven_steps():
            plans["maven"] = maven
        if any(self._project_marker(name) for name in ("build.gradle", "build.gradle.kts")):
            plans["gradle"] = self._gradle_steps()
        if self._project_marker("Cargo.toml"):
            plans["cargo"] = self._cargo_steps()
        if self._project_marker("package.json"):
            manager, scripts = self._package_scripts()
            node = []
            for name, kind in (("build", "compile"), ("test", "test")):
                script = scripts.get(name, "").strip()
                if script and not any(char in script for char in "\n\r;&|<>$" + chr(96)):
                    # The registered npm/yarn/etc gate must not mask an earlier
                    # failed operation in an arbitrary package-script pipeline.
                    import shlex

                    try:
                        argv = shlex.split(script)
                    except ValueError:
                        continue
                    if not argv or argv[0] not in {
                        "tsc", "vue-tsc", "vite", "vitest", "jest", "node", "tsx",
                        "webpack", "next", "ng", "mocha", "svelte-check",
                    }:
                        continue
                    node.append(self._script_step(manager, name, kind, 240))
            if node:
                plans["node"] = tuple(node)
        return plans

    def _package_scripts(self) -> tuple[str, dict[str, str]]:
        if not self._project_marker("package.json"):
            return "", {}
        try:
            data = json.loads(WorkspaceFileSystem(self.root_path, max_file_bytes=262144).read("package.json").content)
        except (OSError, UnicodeError, ValueError, RecursionError):
            return "", {}
        scripts = data.get("scripts") if isinstance(data, dict) else {}
        if not isinstance(scripts, dict):
            scripts = {}
        if (self.root_path / "pnpm-lock.yaml").exists():
            manager = "pnpm"
        elif (self.root_path / "yarn.lock").exists():
            manager = "yarn"
        elif (self.root_path / "bun.lock").exists() or (self.root_path / "bun.lockb").exists():
            manager = "bun"
        else:
            manager = "npm"
        return manager, {str(k): str(v) for k, v in scripts.items()}

    @staticmethod
    def _script_step(manager: str, script: str, kind: str, timeout: int = 180) -> VerificationStep:
        if manager == "npm":
            argv = ["npm", "run", "-s", script]
        elif manager == "yarn":
            argv = ["yarn", script]
        else:
            argv = [manager, "run", script]
        return VerificationStep(f"node.{script}", argv, timeout, kind)

    def _c_build_step(self, target_files: List[str]) -> VerificationStep | None:
        """Compile C changes only from a configured, trusted-path Makefile."""
        for relative in target_files:
            if Path(relative).suffix.casefold() not in {".c", ".cc", ".cpp", ".cxx"}:
                continue
            source = (self.root_path / relative).resolve()
            if not source.is_relative_to(self.root_path):
                continue
            for directory in (source.parent, *source.parents):
                if not directory.is_relative_to(self.root_path):
                    break
                makefile = directory / "Makefile"
                if makefile.is_file() and not makefile.is_symlink():
                    cwd = str(directory.relative_to(self.root_path))
                    return VerificationStep(
                        "c.build", ["make", "-C", cwd, "-j2"], 240, "compile"
                    )
        return None

    def plan_verification(
        self,
        target_files: List[str] | None = None,
        *,
        full: bool = False,
        impact: bool = False,
    ) -> list[VerificationStep]:
        target_files = list(dict.fromkeys(target_files or []))
        if not target_files:
            return []

        if not full:
            steps = self._python_targeted(target_files, impact=impact)
            if self._relevant(target_files, {".java", ".kt", ".kts"}, {"pom.xml"}):
                steps.extend(step for step in self.maven_steps() if step.kind == "compile")
            return steps

        steps: list[VerificationStep] = []
        c_build = self._c_build_step(target_files)
        if c_build is not None:
            steps.append(c_build)

        if self._relevant(
            target_files,
            {".py", ".pyi"},
            {"pyproject.toml", "setup.cfg", "tox.ini"},
        ):
            py_files = [
                p for p in target_files
                if Path(p).suffix.casefold() in {".py", ".pyi"}
            ]
            ruff = self.ruff_executable() if py_files else None
            if ruff:
                steps.append(
                    VerificationStep(
                        "python.lint",
                        [ruff, "check", *py_files],
                        90,
                        "lint",
                        scope="paths",
                    )
                )
            if (self.root_path / "tests").exists():
                if importlib.util.find_spec("pytest") is not None:
                    steps.append(
                        VerificationStep(
                            "python.tests",
                            ["python3", "-m", "pytest", "-q"],
                            180,
                        )
                    )
                else:
                    steps.append(
                        VerificationStep(
                            "python.tests",
                            ["python3", "-m", "unittest", "discover", "tests"],
                            180,
                        )
                    )

        java_relevant = self._relevant(
            target_files,
            {".java", ".kt", ".kts"},
            {
                "pom.xml", "build.gradle", "build.gradle.kts",
                "settings.gradle", "settings.gradle.kts",
            },
        )
        if java_relevant:
            if maven := self.maven_steps():
                steps.extend(maven)
            elif any(
                (self.root_path / name).exists()
                for name in ("gradlew", "build.gradle", "build.gradle.kts")
            ):
                steps.extend(self._gradle_steps())

        if self._relevant(
            target_files,
            {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".vue", ".svelte"},
            {"package.json", "tsconfig.json"},
        ):
            manager, scripts = self._package_scripts()
            if manager:
                typecheck = "typecheck" if scripts.get("typecheck") else "check"
                selected = ((typecheck, "typecheck"), ("build", "compile"), ("lint", "lint"))
                seen_scripts: set[str] = set()
                for script, kind in selected:
                    command = scripts.get(script, "").strip()
                    if command and command not in seen_scripts:
                        steps.append(self._script_step(manager, script, kind))
                        seen_scripts.add(command)
                test_script = scripts.get("test", "")
                if test_script and "no test specified" not in test_script.casefold():
                    steps.append(self._script_step(manager, "test", "test", 240))

        if self._relevant(target_files, {".go"}, {"go.mod", "go.work"}):
            steps.append(
                VerificationStep("go.vet", ["go", "vet", "./..."], 180, "lint")
            )
            steps.append(
                VerificationStep("go.tests", ["go", "test", "./..."], 240)
            )

        if self._relevant(target_files, {".rs"}, {"Cargo.toml", "Cargo.lock"}):
            steps.extend(self._cargo_steps())

        if self._relevant(target_files, {".cs"}, {".sln", ".csproj"}):
            steps.append(
                VerificationStep(
                    "dotnet.build", ["dotnet", "build", "--no-restore"], 240, "compile"
                )
            )
            steps.append(
                VerificationStep(
                    "dotnet.tests", ["dotnet", "test", "--no-build"], 240
                )
            )

        if self._relevant(target_files, {".swift"}, {"Package.swift"}):
            steps.append(
                VerificationStep("swift.build", ["swift", "build"], 240, "compile")
            )
            steps.append(
                VerificationStep("swift.tests", ["swift", "test"], 240)
            )

        if self._relevant(target_files, {".dart"}, {"pubspec.yaml"}):
            steps.append(
                VerificationStep(
                    "dart.analyze", ["dart", "analyze"], 180, "typecheck"
                )
            )
            if (self.root_path / "test").exists():
                steps.append(
                    VerificationStep("dart.tests", ["dart", "test"], 240)
                )

        if (
            self._relevant(target_files, {".rb"}, {"Gemfile", "Rakefile"})
            and (self.root_path / "Rakefile").exists()
        ):
            steps.append(
                VerificationStep(
                    "ruby.tests", ["bundle", "exec", "rake", "test"], 240
                )
            )

        if self._relevant(target_files, {".php"}, {"composer.json"}):
            composer = self.root_path / "composer.json"
            try:
                data = json.loads(composer.read_text(encoding="utf-8")) if composer.exists() else {}
                scripts = data.get("scripts", {}) if isinstance(data, dict) else {}
            except (OSError, UnicodeError, json.JSONDecodeError):
                scripts = {}
            if isinstance(scripts, dict):
                for script, kind in (("lint", "lint"), ("test", "test")):
                    if script in scripts:
                        steps.append(
                            VerificationStep(
                                f"php.{script}",
                                ["composer", script],
                                240,
                                kind,
                            )
                        )

        unique: list[VerificationStep] = []
        seen: set[tuple[str, ...]] = set()
        for step in steps[:12]:
            key = tuple(step.argv)
            if key not in seen:
                unique.append(step)
                seen.add(key)
        return unique

    def detect_test_command(self, target_files: List[str] = None) -> Optional[List[str]]:
        """Compatibility API used by older callers/tests."""
        target_files = target_files or []
        if (self.root_path / "tests").exists() or any(
            f.endswith(".py") for f in target_files
        ):
            return ["python3", "-m", "unittest", "discover", "tests"]
        if (self.root_path / "mvnw").exists():
            return ["./mvnw", "test"]
        if (self.root_path / "pom.xml").exists():
            return ["mvn", "test"]
        if (self.root_path / "gradlew").exists():
            return ["./gradlew", "test"]
        manager, scripts = self._package_scripts()
        if manager and "test" in scripts:
            return self._script_step(manager, "test", "test").argv
        if (self.root_path / "go.mod").exists():
            return ["go", "test", "./..."]
        if (self.root_path / "Cargo.toml").exists():
            return ["cargo", "test", "--quiet"]
        return None
