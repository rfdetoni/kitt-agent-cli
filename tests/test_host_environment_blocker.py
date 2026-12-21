"""Regression for permanent host sandbox failures in the Agent tool loop."""

import unittest

from kitt.core.turn_tool_helpers import (
    _nonretryable_host_environment_failure,
    _stuck_sequence,
    _tool_stall_fingerprint,
    _tool_failure_error_fingerprint,
)


class HostEnvironmentBlockerTests(unittest.TestCase):
    def test_missing_bubblewrap_blocks_unchanged_process_retry(self):
        error = (
            "ERROR: Command sandbox unavailable: Strong sandbox profile "
            "'workspace-write' requires functional bubblewrap >= 0.12"
        )
        self.assertTrue(_nonretryable_host_environment_failure(
            "kitt_runtime", {"operation": "process.run", "arguments": {"argv": ["pytest"]}}, error,
        ))
        self.assertTrue(_nonretryable_host_environment_failure(
            "run_command", {"argv": ["pytest"]}, error,
        ))

    def test_alternating_failed_command_and_unchanged_read_is_stalled(self):
        failed = _tool_stall_fingerprint(
            "kitt_runtime", {"operation": "process.run", "arguments": {"argv": ["pytest"]}},
            success=False, output="1 failed", error="exit code 1",
        )
        observation = _tool_stall_fingerprint(
            "kitt_runtime", {"operation": "repo.read", "arguments": {"path": "README.md"}},
            success=True, output="unchanged file", error=None,
        )
        self.assertTrue(_stuck_sequence([failed, observation, failed, observation]))
        # A successful mutation is evidence of progress, so the loop resets.
        self.assertIsNone(_tool_stall_fingerprint(
            "kitt_runtime", {"operation": "repo.write_file", "arguments": {"path": "a"}},
            success=True, output="written", error=None,
        ))

    def test_repeated_successful_read_batches_do_not_reset_stall_detection(self):
        arguments = {"operation": "repo.batch_read", "arguments": {
            "calls": [{"id": "one", "operation": "repo.read",
                       "arguments": {"path": "README.md"}}],
        }}
        observed = _tool_stall_fingerprint(
            "kitt_runtime", arguments, success=True,
            output='{"calls":[{"id":"one","success":true}]}', error=None,
        )
        self.assertIsNotNone(observed)
        self.assertTrue(_stuck_sequence([observed, observed, observed]))
        self.assertIsNone(_tool_stall_fingerprint(
            "kitt_runtime", {"operation": "repo.write_file", "arguments": {"path": "x"}},
            success=True, output="written", error=None,
        ))

    def test_repeated_discovery_suggests_existing_read_only_flow(self):
        from kitt.core.turn_tool_helpers import _tool_feedback_suffix
        instruction = _tool_feedback_suffix(4, 6, "repo.search")
        self.assertIn("flow.execute", instruction)
        self.assertIn("repo.batch_read", instruction)
        self.assertIn("handles.resolve", instruction)

    def test_first_read_can_finish_without_implying_a_write(self):
        from kitt.core.turn_tool_helpers import _tool_feedback_suffix
        for operation in ("repo.read", "repo.search", "repo.batch_read", "repo.list"):
            instruction = _tool_feedback_suffix(0, 1, operation)
            self.assertIn("A requested write still requires confirmed host mutation", instruction)
            self.assertIn("requires confirmed host mutation", instruction)

    def test_maven_failure_digest_uses_actual_diagnostic_and_command_scope(self):
        import json

        def fingerprint(script, diagnostic, *, cwd=".", network=False, merge=False):
            return _tool_failure_error_fingerprint(
                "kitt_runtime", {"operation": "process.run", "arguments": {
                    "argv": ["sh", "-c", script], "cwd": cwd, "network": network,
                }},
                error="Sandbox command failed; examine returncode and stderr",
                output=json.dumps({"stdout" if merge else "stderr": diagnostic}),
            )

        missing = "[ERROR] Could not resolve dependency example:a:4.1.2"
        same = fingerprint("mvn -q compile", missing)
        self.assertEqual(same, fingerprint("mvn compile -DskipTests 2>&1", "[INFO] scanning\n" + missing, merge=True))
        self.assertNotEqual(same, fingerprint("mvn -q compile", missing.replace("4.1.2", "4.1.3")))
        self.assertNotEqual(same, fingerprint("mvn -q compile", missing, cwd="module"))
        self.assertNotEqual(same, fingerprint("mvn -q compile", missing, network=True))
        self.assertIsNone(fingerprint("mvn -q compile", ""))

    def test_other_failures_can_be_replanned_or_retried(self):
        self.assertFalse(_nonretryable_host_environment_failure(
            "kitt_runtime", {"operation": "process.run"}, "pytest returned exit code 1",
        ))
        self.assertFalse(_nonretryable_host_environment_failure(
            "kitt_runtime", {"operation": "repo.read"}, "Command sandbox unavailable: bubblewrap",
        ))
        self.assertFalse(_nonretryable_host_environment_failure(
            "kitt_runtime", {"operation": "process.run"}, "Execution denied by PolicyEngine",
        ))


if __name__ == "__main__":
    unittest.main()
