from __future__ import annotations

from dataclasses import dataclass
import json

from kitt.validation.pseudocode_manifest import (
    pseudocode_completion_issue,
)
from kitt.goals.completion import CompletionCheck
from kitt.goals.rescue_recipes import gate_fingerprint
from kitt.security.capabilities import CAP_PROCESS_RUN
from kitt.validation.orchestrator import VerificationOrchestrator


@dataclass(frozen=True)
class ContractCheckResult:
    checks: list[CompletionCheck]
    evidence: dict
    evidence_text: str
    paths: list[str]


class ContractCheckRunner:
    """Resolve model-proposed check ids to host-owned verification steps."""

    def __init__(self, runtime):
        self.runtime = runtime

    def run(self, goal, item, paths: list[str]) -> ContractCheckResult:
        unique_paths = list(dict.fromkeys(str(path) for path in paths if str(path).strip()))[:64]
        scanner = getattr(self.runtime, "sensitive_scanner", None)

        def redact(value: str) -> str:
            text = str(value or "")
            if scanner is None:
                return text
            return scanner.scan_and_redact(text).clean_text

        def authorize(step):
            if CAP_PROCESS_RUN not in set(goal.capabilities or []):
                return "DENY"
            return self.runtime.policy.evaluate_tool(
                "run_command",
                {"argv": list(step.argv)},
                origin="SCHEDULE",
                conversation_id=goal.conversation_id,
                workspace_id=self.runtime.workspace_id,
            )

        orchestrator = VerificationOrchestrator(
            self.runtime.canonical_root,
            self.runtime.registry.process_runner,
            authorize_step=authorize,
        )
        report = orchestrator.verify(
            unique_paths,
            check_ids=list(item.check_ids),
            force_full=item.kind == "final",
        )

        checks: list[CompletionCheck] = []
        for diagnostic in report.diagnostics:
            checks.append(
                CompletionCheck(
                    "deterministic",
                    f"{diagnostic.validator}:{diagnostic.path}",
                    bool(diagnostic.ok),
                    redact(str(diagnostic.message or diagnostic.validator)),
                )
            )
        for step in report.steps:
            checks.append(
                CompletionCheck(
                    "deterministic",
                    step.name,
                    bool(step.passed),
                    (
                        redact(
                            f"status={step.status}; returncode={step.returncode}; "
                            f"argv={step.argv!r}\n{step.output}"
                            + ("\nUNTRUSTED compiler diagnostics: " + json.dumps(step.source_diagnostics, ensure_ascii=False)
                               if step.source_diagnostics else "")
                        )
                    )[:6000],
                )
            )

        pseudocode_issue = ""
        if str(getattr(item, "kind", "") or "").lower() == "final":
            pseudocode_issue = pseudocode_completion_issue(
                self.runtime.canonical_root,
                str(getattr(goal, "objective", "") or ""),
            )
            if pseudocode_issue:
                checks.append(
                    CompletionCheck(
                        "deterministic",
                        "Ghidra pseudocode completeness",
                        False,
                        redact(pseudocode_issue)[:6000],
                    )
                )

        if not checks and (item.check_ids or unique_paths):
            checks.append(
                CompletionCheck(
                    "deterministic",
                    "Host verification",
                    bool(report.ok),
                    (
                        redact(
                            f"status={report.status}; checked_paths={unique_paths!r}; "
                            f"{report.command_output or report.failure_message()}"
                        )
                    )[:6000],
                )
            )
        elif not report.ok and all(check.passed for check in checks):
            checks.append(
                CompletionCheck(
                    "deterministic",
                    "Host verification",
                    False,
                    redact(report.failure_message())[:6000],
                )
            )

        raw_evidence = report.as_dict()
        all_checks_passed = all(check.passed for check in checks)
        evidence = {
            "ok": bool(raw_evidence.get("ok")) and all_checks_passed,
            "status": str(raw_evidence.get("status") or "") if all_checks_passed else "FAIL",
            "checked_paths": list(raw_evidence.get("checked_paths") or [])[:64],
            "full_verification": bool(raw_evidence.get("full_verification")),
            "workspace_verified": bool(raw_evidence.get("workspace_verified")),
            "steps": [
                {
                    "name": str(step.get("name") or ""),
                    "kind": str(step.get("kind") or ""),
                    "returncode": step.get("returncode"),
                    "status": str(step.get("status") or ""),
                    "passed": bool(step.get("passed")),
                    "output": redact(str(step.get("output") or ""))[:4000],
                    "evidence_state": str(step.get("evidence_state") or "UNOBSERVED"),
                    "isolated_backend": str(step.get("isolated_backend") or ""),
                    "gate_fingerprint": gate_fingerprint(step["name"], step["argv"]) if step.get("isolated_backend") else "",
                }
                for step in list(raw_evidence.get("steps") or [])[:12]
                if isinstance(step, dict)
            ],
        }
        evidence_text = redact(
            f"status={report.status}; ok={report.ok}; full={report.full_verification}; "
            f"workspace_verified={report.workspace_verified}; "
            f"checked_paths={unique_paths!r}\n"
            + (report.failure_message() if not report.ok else report.command_output)
        ).strip()
        if pseudocode_issue:
            evidence_text = (
                evidence_text + "\nGhidra pseudocode completeness: FAIL; " + pseudocode_issue
            ).strip()
        return ContractCheckResult(checks, evidence, evidence_text[:12000], unique_paths)
