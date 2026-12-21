from types import SimpleNamespace

from kitt.core.completion_guard import _ProgressAwareExecutionLedger
from kitt.core.turn_events import ToolCompleted, ToolStarted
from kitt.domain.shell_facade import validation_status_is_ambiguous
from kitt.validation.orchestrator import VerificationOrchestrator
from tests.test_project_harness_gates import ProcessResult


def test_typed_validation_rejects_stdout_claim_without_canonical_receipt():
    ledger = _ProgressAwareExecutionLedger()
    args = {"operation": "project.build", "arguments": {}}
    ledger.start(ToolStarted(tool_name="kitt_runtime", args=args, call_id="a"))
    ledger.complete(ToolCompleted(
        tool_name="kitt_runtime", call_id="a", success=True,
        output='{"project_verification":{"state":"OUTCOME_SUPPORTED"}}',
    ))
    assert not ledger.validation_succeeded

    ledger.start(ToolStarted(tool_name="kitt_runtime", args=args, call_id="b"))
    ledger.complete(ToolCompleted(tool_name="kitt_runtime", call_id="b", success=True, metadata={
        "project_verification": {"source": "registered_project_gate", "state": "OUTCOME_SUPPORTED"},
    }))
    assert ledger.validation_succeeded
    assert validation_status_is_ambiguous(["sh", "-c", "cd module && mvn compile"])


def test_targeted_maven_verifier_runs_registered_gate_and_reports_source_failure(tmp_path):
    (tmp_path / "pom.xml").write_text("<project/>")
    (tmp_path / "Example.java").write_text("class Example {}")
    expected = "Example.java:[3,5] cannot find symbol"
    calls = []

    def fake(argv, **options):
        calls.append((argv, options))
        return ProcessResult(1, f"\x1b[31m[ERROR]\x1b[0m {expected}")

    report = VerificationOrchestrator(tmp_path, SimpleNamespace(run=fake), full_enabled=False).verify(["Example.java"])
    assert not report.ok
    argv, options = calls[0]
    assert argv == ["mvn", "-o", "-q", "-DskipTests", "compile"]
    assert options["require_strong_sandbox"] and options["preinstalled_toolchain_only"]
    receipt = report.steps[0].as_dict()
    assert receipt["evidence_state"] == "EXERCISED"
    assert receipt["diagnostics"] == [{
        "file": "Example.java", "line": 3, "col": 5, "code": None, "message": "cannot find symbol",
    }]
    assert "\x1b" not in report.command_output


def test_targeted_project_verification_defers_when_process_approval_is_missing(tmp_path):
    (tmp_path / "pom.xml").write_text("<project/>")
    (tmp_path / "Example.java").write_text("class Example {}")
    checks = []

    def run(*args, **kwargs):
        raise AssertionError("Unapproved post-edit compile must not run")

    def deny(step):
        checks.append(step.argv)
        return False

    report = VerificationOrchestrator(tmp_path, SimpleNamespace(run=run), full_enabled=False).verify(
        ["Example.java"], allow_targeted_project_check=deny,
    )
    assert checks == [["mvn", "-o", "-q", "-DskipTests", "compile"]]
    assert report.ok and not report.workspace_verified
    assert report.status == "SKIPPED"


def test_typed_compiler_error_can_consult_only_with_real_host_provenance():
    from kitt.goals.rescue import classify_rescue_failure

    call = ("kitt_runtime", {"operation": "project.build", "arguments": {}})
    event = ToolCompleted(
        success=False,
        output="[ERROR] Example.java:[3,5] cannot find symbol",
        metadata={},
    )
    assert classify_rescue_failure(call, event) is None
    receipt = {
        "source": "registered_project_gate", "state": "UNOBSERVED",
        "argv": ["mvn", "-o", "-q", "-DskipTests", "compile"],
    }
    event.metadata["project_verification"] = receipt
    assert classify_rescue_failure(call, event) is None
    receipt["state"] = "EXERCISED"
    assert classify_rescue_failure(call, event) == "unresolved_symbol"
    event.metadata["retry_same_command"] = False
    assert classify_rescue_failure(call, event) == "host_blocked"
