"""Unified, bounded verification for agent edits.

Cheap syntax/structure checks are always authoritative. Heavier project checks
are planned per language and run only when KITT's persistent full-verification
flag is enabled from the UI, except for cheap targeted tests.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from kitt.domain.maven import invokes_maven, maven_environment_blocker
from kitt.security.execution_sandbox import SandboxUnavailable
from kitt.settings.runtime_flags import verification_full_enabled
from kitt.runtime.output_retention import normalize_terminal_output
from kitt.validation.process_diagnostics import source_diagnostics
from kitt.tools.build_detector import BuildDetector, VerificationStep
from kitt.validation.contract import VerificationContractManager
from kitt.validation.post_edit import GateDiagnostic, PostEditValidator


@dataclass
class VerificationStepResult:
    name: str
    kind: str
    argv: list[str]
    passed: bool
    returncode: int | None = None
    output: str = ""
    status: str = ""
    failure_kind: str | None = None
    source_diagnostics: list[dict] = field(default_factory=list)
    isolated_backend: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "argv": list(self.argv),
            "passed": self.passed,
            "status": self.status or ("PASS" if self.passed else "FAIL"),
            "returncode": self.returncode,
            "output": self.output[:4000],
            "evidence_state": "OUTCOME_SUPPORTED" if self.passed else ("EXERCISED" if self.returncode is not None else "UNOBSERVED"),
            "isolated_backend": self.isolated_backend,
            **({"diagnostics": self.source_diagnostics} if self.source_diagnostics else {}),
            **({"failure_kind": self.failure_kind} if self.failure_kind else {}),
        }


@dataclass
class VerificationReport:
    ok: bool
    diagnostics: list[GateDiagnostic] = field(default_factory=list)
    command: list[str] | None = None
    command_returncode: int | None = None
    command_output: str = ""
    full_verification: bool = False
    steps: list[VerificationStepResult] = field(default_factory=list)
    status: str = ""
    checked_paths: list[str] = field(default_factory=list)
    workspace_verified: bool = False

    def __post_init__(self):
        if not self.status:
            self.status = "PASS" if self.ok else "FAIL"

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "checked_paths": list(self.checked_paths),
            "workspace_verified": self.workspace_verified,
            "diagnostics": [
                {
                    "path": item.path,
                    "validator": item.validator,
                    "ok": item.ok,
                    "message": item.message,
                }
                for item in self.diagnostics
            ],
            "command": self.command,
            "command_returncode": self.command_returncode,
            "command_output": self.command_output[:4000],
            "full_verification": self.full_verification,
            "steps": [step.as_dict() for step in self.steps],
        }

    def failure_message(self) -> str:
        parts = [
            f"{item.path}: {item.validator}: {item.message or 'failed'}"
            for item in self.diagnostics
            if not item.ok
        ]
        for step in self.steps:
            if not step.passed:
                parts.append(
                    f"{step.name} failed ({step.returncode}): {step.output[:2400]}"
                )
        if not parts and not self.ok and self.command_output.strip():
            parts.append(f"{self.status}: {self.command_output.strip()[:2400]}")
        return "\n".join(parts) or "verification failed"


class VerificationOrchestrator:
    """Run cheapest strong checks first, then a bounded workspace-aware plan."""

    def __init__(
        self,
        root: str | Path,
        process_runner=None,
        *,
        full_enabled: bool | Callable[[], bool] | None = None,
        authorize_step: Callable[[VerificationStep], str] | None = None,
        repository_index=None,
    ):
        self.root = Path(root).resolve()
        self.process_runner = process_runner
        self.validator = PostEditValidator(self.root, process_runner)
        self.repository_index = repository_index
        self.detector = BuildDetector(str(self.root), repository_index=repository_index)
        self.contracts = VerificationContractManager(self.root)
        self.full_enabled = full_enabled
        self.authorize_step = authorize_step

    def _full_enabled(self) -> bool:
        if callable(self.full_enabled):
            return bool(self.full_enabled())
        if self.full_enabled is not None:
            return bool(self.full_enabled)
        return verification_full_enabled(False)

    def _plan(self, paths: list[str], full: bool, *, impact: bool = False) -> list[VerificationStep]:
        planned = self.detector.plan_verification(paths, full=full, impact=impact)
        return self.contracts.apply_plan(planned)

    def verify(
        self,
        paths: Iterable[str],
        *,
        check_ids: Iterable[str] | None = None,
        cancellation=None,
        force_full: bool = False,
        allow_targeted_project_check: Callable[[VerificationStep], bool] | None = None,
        diagnostic_path_allowed: Callable[[str], bool] | None = None,
    ) -> VerificationReport:
        unique = list(dict.fromkeys(str(path) for path in paths if path))[:64]
        required = set(check_ids or ())
        native_source = any(Path(path).suffix.casefold() in {
            ".c", ".cc", ".cpp", ".cxx",
        } for path in unique)
        full = bool(force_full) or self._full_enabled() or bool(required) or native_source
        syntax = self.validator.validate_paths(unique)
        diagnostics = list(syntax.diagnostics)
        if not syntax.ok:
            return VerificationReport(
                False,
                diagnostics=diagnostics,
                full_verification=full,
            )

        plan = self._plan(unique, full, impact=not full)
        if not full and allow_targeted_project_check is not None:
            plan = [
                step for step in plan
                if step.name not in {"java.compile", "python.targeted-tests"}
                or allow_targeted_project_check(step)
            ]
        # A contract may require linting after a documentation-only edit.
        # Verify actual workspace Python sources instead of silently marking
        # the required check PASS or declaring it unavailable solely because
        # the changed file has a .md extension.
        if "python.lint" in required and not any(
            step.name == "python.lint" for step in plan
        ):
            ruff = self.detector.ruff_executable()
            has_python = (
                (self.root / "pyproject.toml").is_file()
                or any(self.root.glob("*.py"))
                or any((self.root / "tests").glob("*.py"))
            )
            if ruff and has_python:
                workspace_lint = VerificationStep(
                    "python.lint", [ruff, "check", "."], 90, "lint", scope="workspace"
                )
                plan.extend(self.contracts.apply_plan([workspace_lint]))
        # Explicit targeted checks must remain discoverable when required
        # check_ids switches the verifier into full mode. The full detector
        # intentionally selects project-wide checks instead of sibling tests.
        # Resolve targeted tests through the same trusted contract and policy
        # pipeline, never from an arbitrary workspace command.
        if "python.targeted-tests" in required and not any(
            step.name == "python.targeted-tests" for step in plan
        ):
            plan.extend(
                step for step in self._plan(unique, False)
                if step.name == "python.targeted-tests"
            )
            # A documentation-only contract can still require real Python
            # regression evidence. With no changed Python file to pair with
            # a sibling test, use existing repository tests as a stronger
            # workspace-wide check (never claim a nonexistent targeted test).
            if not any(step.name == "python.targeted-tests" for step in plan):
                root_tests = sorted(self.root.glob("test_*.py"))
                tests_dir = self.root / "tests"
                nested_tests = (
                    sorted(tests_dir.rglob("test_*.py"))
                    if tests_dir.is_dir() else []
                )
                if root_tests:
                    argv = ["python3", "-m", "unittest", "-v",
                            *(path.stem for path in root_tests[:64])]
                elif nested_tests:
                    argv = ["python3", "-m", "unittest", "discover",
                            "-s", "tests", "-p", "test_*.py", "-v"]
                else:
                    argv = None
                if argv is not None:
                    plan.extend(self.contracts.apply_plan([
                        VerificationStep(
                            "python.targeted-tests", argv, 240, "test",
                            scope="workspace",
                        )
                    ]))
        if native_source and not any(step.name == "c.build" for step in plan):
            return VerificationReport(
                False,
                diagnostics=diagnostics,
                full_verification=True,
                checked_paths=unique,
                status="UNAVAILABLE",
                command_output=(
                    "C/C++ source verification requires a configured Makefile "
                    "under the authorized workspace; structural checks alone "
                    "cannot prove Wine/native builds. Configure the build tree "
                    "and retry; do not mark this contract item DONE."
                ),
            )
        if required:
            plan = [step for step in plan if step.name in required]
            missing = required - {step.name for step in plan}
            if missing:
                return VerificationReport(False, diagnostics=diagnostics, full_verification=full, status="UNAVAILABLE",
                    command_output="Unavailable verification steps: " + ", ".join(sorted(missing)))
        if not plan:
            status = "SKIPPED" if not full and self._plan(unique, True) else "NOT_APPLICABLE"
            return VerificationReport(True, diagnostics=diagnostics, full_verification=full, status=status)
        if self.process_runner is None:
            return VerificationReport(False, diagnostics=diagnostics, command=plan[0].argv,
                full_verification=full, status="UNAVAILABLE", command_output="Verification executor is unavailable")

        step_results: list[VerificationStepResult] = []
        for step in plan:
            is_maven = invokes_maven(step.argv)
            if self.authorize_step is not None:
                try:
                    decision = str(self.authorize_step(step) or "DENY").upper()
                except Exception as exc:
                    decision = f"ERROR:{type(exc).__name__}:{exc}"
                if decision != "ALLOW":
                    status = "APPROVAL_REQUIRED" if decision == "ASK" else "DENIED"
                    output = f"Host policy rejected verification step {step.name}: {decision}"
                    step_result = VerificationStepResult(
                        step.name,
                        step.kind,
                        list(step.argv),
                        False,
                        None,
                        output,
                        status,
                    )
                    step_results.append(step_result)
                    diagnostics.append(
                        GateDiagnostic("<project>", f"verification.{step.kind}", False, output)
                    )
                    return VerificationReport(
                        False,
                        diagnostics=diagnostics,
                        command=list(step.argv),
                        command_output=output,
                        full_verification=full,
                        steps=step_results,
                        status=status,
                        checked_paths=unique,
                    )
            failure_kind = None
            compiler_diagnostics = []
            isolated_backend = ""
            try:
                # Project checks can run plugins, build scripts and tests.
                # No verification command may fall through to the host.
                result = self.process_runner.run(
                    step.argv,
                    timeout_seconds=step.timeout_seconds,
                    sandbox_profile="workspace-write",
                    require_strong_sandbox=True,
                    preinstalled_toolchain_only=True,
                    prefer_docker_toolchain=is_maven,
                    **({"cancellation": cancellation} if cancellation is not None else {}),
                )
                returncode = int(getattr(result, "returncode", 1))
                timed_out = bool(getattr(result, "timed_out", False))
                cancelled = bool(getattr(result, "cancelled", False))
                passed = returncode == 0 and not timed_out and not cancelled
                if getattr(result, "sandbox_strong", False) is True and getattr(result, "sandbox_network_isolated", False) is True:
                    isolated_backend = getattr(result, "sandbox_backend", "")
                stdout = normalize_terminal_output(str(getattr(result, "stdout", "") or ""))
                stderr = normalize_terminal_output(str(getattr(result, "stderr", "") or ""))
                output = (stderr or stdout).strip()[:4000]
                if not passed:
                    compiler_diagnostics = source_diagnostics(
                        stdout, stderr, self.root,
                        repository_index=self.repository_index, path_allowed=diagnostic_path_allowed,
                    )
                status = "TIMED_OUT" if timed_out else ("CANCELLED" if cancelled else ("PASS" if passed else "FAIL"))
                if is_maven and status == "FAIL":
                    # Maven often emits build errors on stdout, even when the
                    # JVM also writes warnings to stderr.
                    raw_output = "\n".join(part.strip() for part in (stdout, stderr) if part.strip())
                    blocker = maven_environment_blocker(
                        raw_output,
                        network_isolated=bool(getattr(result, "sandbox_network_isolated", False)),
                    )
                    output = raw_output[:4000]
                    if blocker is not None:
                        failure_kind, hint = blocker
                        status = "UNAVAILABLE"
                        output = f"{hint}\n{output}"[:4000]
            except SandboxUnavailable as exc:
                returncode = None
                passed = False
                status = "UNAVAILABLE"
                failure_kind = "MAVEN_SANDBOX_UNAVAILABLE" if is_maven else None
                hint = (
                    "Maven verification needs a network-isolated workspace sandbox. "
                    "Configure a supported worker, then retry. "
                    if is_maven else ""
                )
                output = f"{hint}{exc}"[:4000]
            except Exception as exc:
                returncode = None
                passed = False
                status = "UNAVAILABLE"
                output = f"{type(exc).__name__}: {exc}"[:4000]

            step_result = VerificationStepResult(
                step.name,
                step.kind,
                list(step.argv),
                passed,
                returncode,
                output,
                status,
                failure_kind,
                compiler_diagnostics,
                isolated_backend,
            )
            step_results.append(step_result)
            if not passed:
                diagnostics.append(
                    GateDiagnostic(
                        "<project>",
                        f"verification.{step.kind}",
                        False,
                        output[:1200],
                    )
                )
                return VerificationReport(
                    False,
                    diagnostics=diagnostics,
                    command=list(step.argv),
                    command_returncode=returncode,
                    command_output=output,
                    full_verification=full,
                    steps=step_results,
                    status=status,
                )

        last = step_results[-1] if step_results else None
        return VerificationReport(
            True,
            diagnostics=diagnostics,
            command=list(last.argv) if last else None,
            command_returncode=last.returncode if last else None,
            command_output=last.output if last else "",
            full_verification=full,
            steps=step_results,
            checked_paths=unique,
            workspace_verified=any(step.scope == "workspace" for step in plan),
        )
