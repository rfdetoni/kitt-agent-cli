import tempfile
import unittest
from pathlib import Path

from kitt.core.autonomy_policy import AutonomyPolicy
from kitt.tools.policy_engine import PolicyEngine
from kitt.security.workspace_file_surface import observe_write_target, verify_write


class MobileAutonomyTests(unittest.TestCase):
    def test_modes_and_path_boundary(self):
        with tempfile.TemporaryDirectory() as root:
            args = {"path": "index.html", "content": "hello"}
            for mode, decision in (("read_only", "DENY"), ("supervised", "ASK"), ("autonomous", "ALLOW")):
                policy = PolicyEngine(root, autonomy=AutonomyPolicy.preset(mode))
                policy.workspace_file_tools_only = True
                self.assertEqual(policy.evaluate_tool("write_file", args), decision)
                self.assertEqual(policy.evaluate_tool("write_file", {"path": "../escape", "content": "x"}), "DENY")
                self.assertEqual(policy.evaluate_tool("run_command", {"argv": ["echo", "x"]}), "DENY")
                if mode == "read_only":
                    self.assertEqual(policy.evaluate_tool("kitt_runtime", {"operation": "repo.write_file", "arguments": args}), "DENY")

    def test_write_classification(self):
        with tempfile.TemporaryDirectory() as root:
            args = {"path": "a.txt", "content": "new"}
            self.assertEqual(observe_write_target(root, args), "created")
            Path(root, "a.txt").write_text("old")
            self.assertEqual(observe_write_target(root, args), "modified")
            Path(root, "a.txt").write_text("new")
            self.assertEqual(observe_write_target(root, args), "unchanged")
            self.assertTrue(verify_write(root, args)["verified"])
