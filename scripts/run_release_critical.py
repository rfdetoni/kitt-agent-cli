from __future__ import annotations

from pathlib import Path
import argparse

import pytest
import faulthandler
import sys


ROOT = Path(__file__).resolve().parents[1]

RELEASE_CRITICAL_TESTS = (
    "tests/test_smoke.py",
    "tests/test_architecture_boundaries.py",
    "tests/test_sqlite_requirements.py",
    "tests/test_harness_context.py",
    "tests/test_harness_refinement_atomicity.py",
    "tests/test_presentation_io.py",
    "tests/test_runtime_flags_storage.py",
    "tests/test_skill_worker_limits.py",
    "tests/test_computer_artifact_stream.py",
    "tests/test_execution_budget.py",
    "tests/test_run_coordinator.py",
    "tests/test_review_boundaries.py",
    "tests/test_workspace_recovery_acceptance.py",
    "tests/test_agent_runtime_tool_leases.py",
    "tests/test_turn_processor_decomposition.py",
    "tests/test_event_ledger_replay.py",
    "tests/test_completion_contract.py",
    "tests/test_goal_contract.py",
    "tests/test_contract_progress.py",
    "tests/test_verification_contract.py",
    "tests/test_tool_payload_contract.py",
    "tests/test_tool_registry.py",
    "tests/test_json_sandbox_python.py",
    "tests/test_tool_result_evidence.py",
    "tests/test_rea_evidence_v2.py",
    "tests/test_provider_auth_contract.py",
    "tests/test_provider_catalog_contract.py",
    "tests/test_provider_runtime_contract.py",
    "tests/test_kitt_reverse_proxy_compat.py",
    "tests/test_cancellation_real_stop.py",
    "tests/test_approvals_cas_atomic.py",
    "tests/test_autonomy_policy.py",
    "tests/test_security_and_policies.py",
    "tests/test_credentials_security.py",
    "tests/test_secret_observability_boundaries.py",
    "tests/test_safe_runtime_approval_delegation.py",
    "tests/test_extension_security.py",
    "tests/test_installer_service_shutdown.py",
    "tests/test_runtime_resilience.py",
    "tests/test_retry_budget_accounting.py",
    "tests/test_prompt_no_duplication.py",
    "tests/test_required_workspace_mutation_guard.py",
    "tests/test_specialist_agents.py",
    "tests/test_agent_model_router.py",
    "tests/test_children_events.py",
    "tests/test_child_lifecycle_guards.py",
    "tests/test_tui_behavioral.py",
    "tests/test_cli_banner_version.py",
    "tests/test_continuous_agent_runtime.py",
    "tests/test_agentic_remaining_acceptance.py",
    "tests/test_learn_privacy_acceptance.py",
    "tests/test_reverse_proxy_predispatch.py",
    "tests/test_reverse_proxy_binding_trust.py",
    "tests/test_task_plan_child_manager.py",
    "tests/test_plan_parallel_dispatch.py",
    "tests/test_auto_contract_parallel_children.py",
    "tests/memory/test_memory_manager_shared.py",
    "tests/memory/test_shared_memory_client.py",
    "tests/native/test_kitt_integration_contract.py",
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--full", action="store_true", help="Run all tests once, including mandatory release contracts")
    args = parser.parse_args()
    missing = [path for path in RELEASE_CRITICAL_TESTS if not (ROOT / path).is_file()]
    if missing:
        raise SystemExit(f"release-critical test paths are missing: {missing}")
    # A prior 15-minute CI timeout emitted no test name because -q and stdout
    # buffering concealed the blocked case. Preserve ALL test contracts.
    faulthandler.enable()
    faulthandler.dump_traceback_later(240, repeat=False, file=sys.stderr)
    class FailureAnnotations:
        """Surface failed nodeids as CI annotations.

        The job log is not always reachable from automation; an
        annotation naming each failed test is. Escaping follows the
        GitHub workflow-command rules.
        """

        def __init__(self) -> None:
            self.failed: list[str] = []

        def pytest_runtest_logreport(self, report) -> None:
            if report.failed and report.nodeid not in self.failed:
                self.failed.append(report.nodeid)

        def emit(self) -> None:
            for nodeid in self.failed:
                escaped = (
                    nodeid.replace("%", "%25")
                    .replace("\r", "%0D")
                    .replace("\n", "%0A")
                )
                path = nodeid.split("::", 1)[0]
                print(
                    f"::error file={path},line=1,title=critical contracts::{escaped}",
                    flush=True,
                )
            if not self.failed:
                print("::notice title=critical contracts::suite passed", flush=True)

    annotations = FailureAnnotations()
    try:
        if args.full:
            # pytest's full suite covers these paths and the previously repeated
            # focused groups. Explicitly validate mandatory test collection too.
            class CriticalCoverage:
                def pytest_collection_finish(self, session):
                    collected = {Path(item.path).resolve() for item in session.items}
                    absent = [path for path in RELEASE_CRITICAL_TESTS
                              if (ROOT / path).resolve() not in collected]
                    if absent:
                        pytest.exit(f"release-critical tests not collected: {absent}", returncode=1)

            return int(pytest.main(
                ["-q", "--durations=10", str(ROOT / "tests")],
                plugins=[CriticalCoverage(), annotations],
            ))
        return int(pytest.main(
            ["-vv", "--maxfail=1", "--durations=10", *RELEASE_CRITICAL_TESTS],
            plugins=[annotations],
        ))
    finally:
        annotations.emit()
        faulthandler.cancel_dump_traceback_later()


if __name__ == "__main__":
    raise SystemExit(main())
