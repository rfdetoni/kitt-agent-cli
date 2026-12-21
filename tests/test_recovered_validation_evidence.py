from kitt.core.completion_guard import _ProgressAwareExecutionLedger, build_completion_contract
from kitt.core.turn_events import ToolCompleted, ToolStarted


def test_validation_evidence_does_not_survive_mutation_or_failed_retry():
    ledger = _ProgressAwareExecutionLedger()
    args = {"operation": "process.run", "arguments": {"argv": ["npm", "run", "build"]}}

    def validate(call_id, success):
        ledger.start(ToolStarted(tool_name="kitt_runtime", args=args, call_id=call_id))
        ledger.complete(ToolCompleted(tool_name="kitt_runtime", success=success,
                                     output="build result", call_id=call_id))

    validate("first", True)
    assert ledger.validation_succeeded
    validate("second", False)
    assert not ledger.validation_succeeded
    validate("third", True)
    assert ledger.validation_succeeded
    ledger.start(ToolStarted(tool_name="kitt_runtime", call_id="edit",
                            args={"operation": "repo.write_file",
                                  "arguments": {"path": "src.py", "content": "pass"}}))
    ledger.complete(ToolCompleted(tool_name="kitt_runtime", success=True,
                                 output="written", call_id="edit"))
    assert not ledger.validation_succeeded
    assert not ledger.validated_scopes


def test_explicit_test_request_requires_validation_without_creation():
    assert build_completion_contract("Teste o projeto com npm run build").require_validation
    assert not build_completion_contract("Explain how tests work").require_validation


def test_piped_maven_compile_is_not_successful_validation():
    ledger = _ProgressAwareExecutionLedger()
    args = {"operation": "process.run", "arguments": {
        "argv": ["sh", "-c", "mvn compile 2>&1 | tail -40"]}}
    ledger.start(ToolStarted(tool_name="kitt_runtime", args=args, call_id="piped"))
    ledger.complete(ToolCompleted(tool_name="kitt_runtime", success=True,
                                  output="BUILD FAILURE", call_id="piped"))
    assert not ledger.validation_succeeded

    args["arguments"]["argv"][2] = "mvn compile"
    ledger.start(ToolStarted(tool_name="kitt_runtime", args=args, call_id="direct"))
    ledger.complete(ToolCompleted(tool_name="kitt_runtime", success=True,
                                  output="BUILD SUCCESS", call_id="direct"))
    assert ledger.validation_succeeded


def test_maven_flags_and_trailing_shell_commands_cannot_claim_a_pass():
    for argv in (
        ["sh", "-c", "mvn -B -q test; echo 'complete'"],
        ["sh", "-c", "mvn -q test || true"],
        ["sh", "-c", "mvn -B test # detail\necho 'complete'"],
        ["mvn", "-B", "--fail-never", "test"],
    ):
        ledger = _ProgressAwareExecutionLedger()
        args = {"operation": "process.run", "arguments": {"argv": argv}}
        ledger.start(ToolStarted(tool_name="kitt_runtime", args=args, call_id="build"))
        ledger.complete(ToolCompleted(tool_name="kitt_runtime", success=True,
                                      output="wrapper returned zero", call_id="build"))
        assert not ledger.validation_succeeded
    ledger = _ProgressAwareExecutionLedger()
    args["arguments"]["argv"] = ["mvn", "-B", "-DskipTests", "compile"]
    ledger.start(ToolStarted(tool_name="kitt_runtime", args=args, call_id="compile"))
    ledger.complete(ToolCompleted(tool_name="kitt_runtime", success=True, call_id="compile"))
    assert ledger.validation_succeeded
