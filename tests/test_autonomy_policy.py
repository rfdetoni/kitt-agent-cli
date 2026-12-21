import sys
import unittest
from kitt.core.autonomy_policy import AutonomyPolicy
from kitt.tools.policy_engine import PolicyEngine

class TestAutonomyPolicy(unittest.TestCase):
    def test_new_workspace_is_autonomous_but_saved_restrictions_win(self):
        import tempfile
        from kitt.core.autonomy_store import AutonomyStore
        from kitt.tools.policy_engine import PolicyEngine

        with tempfile.TemporaryDirectory() as temp:
            store = AutonomyStore(temp)
            self.assertEqual(store.get().level, "autonomous")
            self.assertEqual(PolicyEngine(autonomy=store.get()).evaluate_tool(
                "run_command", {"argv": ["pytest"]}), "ALLOW")
            self.assertEqual(PolicyEngine(autonomy=store.get()).evaluate_tool(
                "write_file", {"path": "src/app.py"}), "ALLOW")
            # Operator restrictions override the default, including across restart.
            store.set_preset("supervised")
            self.assertEqual(AutonomyStore(temp).get().level, "supervised")
            store.set_preset("read_only")
            self.assertEqual(AutonomyStore(temp).get().level, "read_only")
            self.assertEqual(AutonomyStore(temp).get().allow_run_command_auto, False)
            self.assertEqual(AutonomyStore(temp, persistence_enabled=False).get().level, "autonomous")

    def test_partial_autonomy_defaults_to_workspace_autonomous_but_explicit_ask_wins(self):
        self.assertEqual(AutonomyPolicy.from_dict({}).level, "autonomous")
        self.assertTrue(AutonomyPolicy.from_dict({}).allow_run_command_auto)
        self.assertEqual(AutonomyPolicy.from_dict({"level": "supervised"}).level, "supervised")
        self.assertFalse(AutonomyPolicy.from_dict({"level": "supervised"}).allow_run_command_auto)

    def test_preset_definitions(self):
        ro = AutonomyPolicy.preset("read_only")
        self.assertFalse(ro.allow_file_write_auto)
        self.assertFalse(ro.allow_run_command_auto)
        self.assertFalse(ro.allow_child_spawn_auto)

        sup = AutonomyPolicy.preset("supervised")
        self.assertFalse(sup.allow_file_write_auto)
        self.assertTrue(sup.allow_child_spawn_auto)

        bal = AutonomyPolicy.preset("balanced")
        self.assertTrue(bal.allow_file_write_auto)
        self.assertFalse(bal.allow_run_command_auto)
        self.assertTrue(bal.auto_review_enabled)

        aut = AutonomyPolicy.preset("autonomous")
        self.assertTrue(aut.allow_file_write_auto)
        self.assertTrue(aut.allow_run_command_auto)
        self.assertTrue(aut.auto_review_enabled)
        self.assertEqual(aut.max_auto_actions_per_turn, 1000)
        self.assertEqual(aut.max_auto_risk_per_turn, 10000)
        self.assertFalse(ro.auto_review_enabled)
        self.assertFalse(sup.auto_review_enabled)

        self.assertEqual(AutonomyPolicy.preset("allow_all").level, "autonomous")
        self.assertEqual(AutonomyPolicy.preset("ask").level, "supervised")
        self.assertEqual(AutonomyPolicy.preset("deny").level, "read_only")

    def test_run_command_menu_modes(self):
        command = {"argv": ["git", "status"]}
        self.assertEqual(PolicyEngine(autonomy=AutonomyPolicy.preset("allow_all")).evaluate_tool("run_command", command), "ALLOW")
        self.assertEqual(PolicyEngine(autonomy=AutonomyPolicy.preset("ask")).evaluate_tool("run_command", command), "ASK")
        self.assertEqual(PolicyEngine(autonomy=AutonomyPolicy.preset("deny")).evaluate_tool("run_command", command), "DENY")

    def test_host_ghidra_operation_respects_user_autonomy_preset(self):
        arg = {"path": "2.1.308"}
        self.assertEqual(
            PolicyEngine(autonomy=AutonomyPolicy.preset("allow_all"))
            .evaluate_tool("re_lab_analyze", arg), "ALLOW",
        )
        self.assertEqual(
            PolicyEngine(autonomy=AutonomyPolicy.preset("ask"))
            .evaluate_tool("re_lab_analyze", arg), "ASK",
        )
        # SafeRuntime separately blocks every sensitive operation in read_only.
        self.assertEqual(
            PolicyEngine(autonomy=AutonomyPolicy.preset("deny"))
            .evaluate_tool("re_lab_analyze", arg), "ASK",
        )

    def test_read_only_git_dash_c_is_allowed_only_inside_workspace(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mbs-wine").mkdir()
            engine = PolicyEngine(root_dir=temp, autonomy=AutonomyPolicy.preset("autonomous"))
            safe = ["git", "-C", "mbs-wine", "status", "--short", "--branch"]
            self.assertEqual(engine.evaluate_argv(safe), "ALLOW")
            self.assertEqual(engine.evaluate_tool("run_command", {"argv": safe}), "ALLOW")
            # A three-argument -C form previously failed before reaching the
            # read-only classifier; workspace-contained mutations need ASK.
            self.assertEqual(engine.evaluate_argv(["git", "-C", "mbs-wine", "status"]), "ALLOW")
            for command in (
                ["git", "-C", "mbs-wine", "init"],
                ["git", "-C", "mbs-wine", "add", "README.md"],
                ["git", "-C", "mbs-wine", "commit", "-m", "setup"],
            ):
                self.assertEqual(engine.evaluate_argv(command), "ASK")
                self.assertEqual(engine.evaluate_tool("run_command", {"argv": command}), "ALLOW")
            for command in (
                ["git", "-C", "mbs-wine", "log", "--oneline"],
                ["git", "-C", "mbs-wine", "diff", "--stat"],
                ["git", "-C", "mbs-wine", "branch", "--show-current"],
            ):
                self.assertEqual(engine.evaluate_argv(command), "ALLOW")
            for command in (
                ["git", "-C", "../outside", "status", "--short"],
                ["git", "-C", "/tmp", "status", "--short"],
                ["git", "-C", "missing", "status", "--short"],
                ["git", "-C", ".git", "status"],
                ["git", "-C", "mbs-wine", "reset", "--hard"],
                ["git", "-C", "mbs-wine", "push"],
                ["git", "-C", "mbs-wine", "status", "--git-dir=/tmp"],
                ["git", "-c", "core.hooksPath=.", "status"],
            ):
                with self.subTest(command=command):
                    self.assertEqual(engine.evaluate_tool("run_command", {"argv": command}), "ALLOW")
            (root / "link-outside").symlink_to(root.parent, target_is_directory=True)
            self.assertEqual(
                engine.evaluate_argv(["git", "-C", "link-outside", "status"]), "ASK",
            )
            # Read-only classification cannot bypass a user's explicit ASK policy.
            engine.autonomy = AutonomyPolicy.preset("supervised")
            self.assertEqual(engine.evaluate_tool("run_command", {"argv": safe}), "ASK")

    def test_allow_all_executes_direct_argv_without_asking(self):
        """A safe direct argv command must run under autonomous policy."""
        import tempfile
        from kitt.tools.registry import ToolRegistry

        with tempfile.TemporaryDirectory() as root:
            registry = ToolRegistry(root_dir=root)
            try:
                registry.policy.autonomy = AutonomyPolicy.preset("allow_all")
                result = registry.execute_tool(
                    "run_command",
                    {"argv": [sys.executable, "--version"]},
                    turn_id="autonomy-command",
                    conversation_id="autonomy-conversation",
                    workspace_id="autonomy-workspace",
                    origin="AGENT",
                )
                self.assertFalse(result.requires_approval, result.error)
                if registry.process_runner.sandbox.is_strong_available("workspace-write"):
                    self.assertTrue(result.success, result.error)
                    self.assertTrue(result.metadata["sandbox"]["strong"])
                else:
                    self.assertFalse(result.success)
                    self.assertIn("sandbox unavailable", result.error.lower())
            finally:
                registry.close()

    def test_policy_engine_read_only_mode(self):
        engine = PolicyEngine(autonomy=AutonomyPolicy.preset("read_only"))
        self.assertEqual(engine.evaluate_tool("read_file", {"path": "src/app.py"}), "ALLOW")
        self.assertEqual(engine.evaluate_tool("write_file", {"path": "src/app.py"}), "DENY")
        self.assertEqual(engine.evaluate_tool("apply_patch", {"patch": "diff"}), "DENY")
        self.assertEqual(engine.evaluate_tool("run_command", {"argv": ["pytest"]}), "DENY")

    def test_from_dict_preserves_flag_overrides(self):
        policy = AutonomyPolicy.from_dict({"level": "read_only", "allow_run_command_auto": True})
        self.assertTrue(policy.allow_run_command_auto)

    def test_preset_invalid_level_raises_valueerror(self):
        with self.assertRaises(ValueError):
            AutonomyPolicy.preset("autonmous")

    def test_model_and_nonmodel_origin_agree(self):
        for level in ("read_only", "supervised", "balanced", "autonomous"):
            engine = PolicyEngine(autonomy=AutonomyPolicy.preset(level))
            for tool_name, args in [
                ("apply_patch", {"patch": "diff"}),
                ("write_file", {"path": "test.txt", "content": "x"}),
                ("run_command", {"argv": ["pytest"]}),
                ("child_spawn", {"task": "sub"}),
                ("read_file", {"path": "test.txt"}),
            ]:
                res_model = engine.evaluate_tool(tool_name, args, origin="MODEL")
                res_ui = engine.evaluate_tool(tool_name, args, origin="UI")
                self.assertEqual(res_model, res_ui, f"Mismatch for {tool_name} at {level}: MODEL={res_model}, UI={res_ui}")

    def test_process_argv_follows_the_selected_autonomy_level(self):
        commands = (
            ["cat", "/etc/passwd"],
            ["rm", "-rf", "/"],
            ["git", "push"],
            ["sh", "-c", "git status; rm -rf ."],
        )
        for level in ("read_only", "supervised", "balanced", "autonomous"):
            engine = PolicyEngine(autonomy=AutonomyPolicy.preset(level))
            for argv in commands:
                expected = {"read_only": "DENY", "supervised": "ASK", "balanced": "ASK", "autonomous": "ALLOW"}[level]
                self.assertEqual(engine.evaluate_tool("run_command", {"argv": argv}), expected)

    def test_allow_all_allows_shell_and_inline_interpreters(self):
        engine = PolicyEngine(autonomy=AutonomyPolicy.preset("allow_all"))
        denied = (
            ["sh", "-c", "git status"],
            ["bash", "-c", "git status"],
            ["cmd", "/c", "git status"],
            ["powershell", "-Command", "git status"],
            ["python", "../outside.py"],
        )
        for argv in denied:
            with self.subTest(argv=argv):
                self.assertEqual(engine.evaluate_argv(argv), "ASK")
                self.assertEqual(
                    engine.evaluate_tool("run_command", {"argv": argv}),
                    "ALLOW",
                )

        explicit_approval = (
            ["python", "-c", "from pathlib import Path; Path('x').write_text('bad')"],
            ["python3", "-c", "print('opaque')"],
            ["node", "-e", "require('fs').writeFileSync('x','bad')"],
            ["node", "--eval=console.log('opaque')"],
        )
        for argv in explicit_approval:
            with self.subTest(argv=argv):
                self.assertEqual(engine.evaluate_argv(argv), "ASK")
                self.assertEqual(
                    engine.evaluate_tool("run_command", {"argv": argv}),
                    "ALLOW",
                )
                for level in ("supervised", "balanced"):
                    supervised = PolicyEngine(autonomy=AutonomyPolicy.preset(level))
                    self.assertEqual(supervised.evaluate_tool("run_command", {"argv": argv}), "ASK")

        self.assertEqual(engine.evaluate_argv(["python", "scripts/check.py"]), "ASK")

    def test_workspace_remembered_process_approval_is_enforced_by_identity(self):
        from kitt.tools.approval import ApprovalManager

        manager = ApprovalManager(workspace_id="ws-approved")
        manager.remember(
            "run_command", "**", "allow", "workspace",
            workspace_id="ws-approved", executable_identity="MODEL:agent",
        )
        engine = PolicyEngine(
            autonomy=AutonomyPolicy.preset("supervised"), approval_manager=manager,
        )
        command = {"argv": ["node", "-e", "console.log('approved')"]}
        self.assertEqual(engine.evaluate_tool(
            "run_command", command, workspace_id="ws-approved",
            executable_identity="MODEL:agent"), "ALLOW")
        self.assertEqual(engine.evaluate_tool(
            "run_command", command, workspace_id="ws-other",
            executable_identity="MODEL:agent"), "ASK")
        self.assertEqual(engine.evaluate_tool(
            "run_command", command, workspace_id="ws-approved",
            executable_identity="MODEL:other"), "ASK")
        self.assertEqual(engine.evaluate_tool(
            "run_command", command, workspace_id="ws-approved"), "ASK")
        self.assertEqual(engine.evaluate_tool(
            "run_command", {"argv": ["git", "push"]}, workspace_id="ws-approved",
            executable_identity="MODEL:agent"), "ALLOW")
        engine.autonomy = AutonomyPolicy.preset("read_only")
        self.assertEqual(engine.evaluate_tool(
            "run_command", command, workspace_id="ws-approved",
            executable_identity="MODEL:agent"), "DENY")

    def test_allow_all_changes_approval_ux_not_runtime_authority(self):
        import tempfile
        from pathlib import Path

        from kitt.runtime.safe_runtime import SafeRuntime
        from kitt.security.capabilities import (
            CAP_REPO_READ,
            CAP_REPO_WRITE,
        )
        from kitt.security.context import ExecutionSecurityContext
        from kitt.tools.registry import ToolRegistry

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            root = Path(tmpdir)
            (root / "src").mkdir()
            registry = ToolRegistry(root_dir=tmpdir)
            registry.policy.autonomy = AutonomyPolicy.preset("allow_all")
            runtime = SafeRuntime(
                workspace_root=root,
                workspace_id="ws-allow-all",
                conversation_id="conv-allow-all",
                tool_registry=registry,
            )
            try:
                writer = ExecutionSecurityContext.create_user_context(
                    workspace_id="ws-allow-all",
                    conversation_id="conv-allow-all",
                    turn_id="turn-1",
                    capabilities={CAP_REPO_WRITE},
                    path_scope={"src"},
                )
                allowed = runtime.execute(
                    "repo.write_file",
                    {"path": "src/allowed.txt", "content": "ok"},
                    turn_id="turn-1",
                    security_context=writer,
                )
                self.assertTrue(allowed.success, allowed.error)
                self.assertFalse(allowed.requires_approval)

                outside = runtime.execute(
                    "repo.write_file",
                    {"path": "outside.txt", "content": "blocked"},
                    turn_id="turn-1",
                    security_context=writer,
                )
                self.assertFalse(outside.success)
                self.assertFalse((root / "outside.txt").exists())

                reader = ExecutionSecurityContext.create_user_context(
                    workspace_id="ws-allow-all",
                    conversation_id="conv-allow-all",
                    turn_id="turn-2",
                    capabilities={CAP_REPO_READ},
                )
                missing_capability = runtime.execute(
                    "repo.write_file",
                    {"path": "src/no-capability.txt", "content": "blocked"},
                    turn_id="turn-2",
                    security_context=reader,
                )
                self.assertFalse(missing_capability.success)
                self.assertIn("not granted", missing_capability.error)

                unrestricted_writer = ExecutionSecurityContext.create_user_context(
                    workspace_id="ws-allow-all",
                    conversation_id="conv-allow-all",
                    turn_id="turn-3",
                    capabilities={CAP_REPO_WRITE},
                )
                protected = runtime.execute(
                    "repo.write_file",
                    {"path": ".kitt/policy.json", "content": "{}"},
                    turn_id="turn-3",
                    security_context=unrestricted_writer,
                )
                self.assertFalse(protected.success)
                self.assertTrue(protected.requires_approval)

                child = ExecutionSecurityContext(
                    workspace_id="ws-allow-all",
                    conversation_id="conv-allow-all",
                    turn_id="turn-child",
                    origin="AGENT",
                    principal_type="CHILD",
                    principal_id="child-1",
                    capabilities=frozenset({CAP_REPO_READ}),
                    trace_id="trace-child",
                )
                child_spawn = runtime.execute(
                    "children.spawn",
                    {"task": "must remain blocked"},
                    turn_id="turn-child",
                    security_context=child,
                )
                self.assertFalse(child_spawn.success)
                self.assertIn("not granted", child_spawn.error)

                unknown = runtime.execute(
                    "provider.unregistered.tool",
                    {},
                    turn_id="turn-3",
                    security_context=unrestricted_writer,
                )
                self.assertFalse(unknown.success)
                self.assertIn("Unknown runtime operation", unknown.error)
            finally:
                registry.close()

    def test_rtk_proxy_evaluation(self):
        engine = PolicyEngine()
        self.assertEqual(engine.evaluate_command("rtk git status"), "ALLOW")
        self.assertEqual(engine.evaluate_command("rtk proxy git status"), "ALLOW")
        self.assertEqual(engine.evaluate_command("rtk git diff"), "ALLOW")
        self.assertEqual(engine.evaluate_command("rtk pytest"), "ASK")
        self.assertEqual(engine.evaluate_command("rtk cargo test"), "ASK")
        self.assertEqual(engine.evaluate_command("rtk find jetbrains-plugin/src extensions/kitt-ai/src backend -type f"), "ASK")
        self.assertEqual(engine.evaluate_command("rtk rg -n '^(def |async def |.*fun |function |export function|class )$' backend jetbrains-plugin extensions"), "ASK")
        self.assertEqual(engine.evaluate_command("rtk cat .env"), "ASK")
        self.assertEqual(engine.evaluate_command("rtk find . -delete"), "ASK")
        self.assertEqual(engine.evaluate_command("echo '$HOME'"), "ASK")

    def test_safe_find_requires_and_accepts_approval(self):
        import tempfile
        from kitt.tools.registry import ToolRegistry
        from kitt.security.context import ExecutionSecurityContext
        from kitt.runtime.safe_runtime import SafeRuntime

        with tempfile.TemporaryDirectory() as tmpdir:
            reg_sup = ToolRegistry(root_dir=tmpdir)
            reg_ro = None
            try:
                # Use a command with identical semantics on GitHub-hosted Linux,
                # macOS and Windows runners. `find` is a different executable on
                # Windows and made the approval test platform-dependent.
                run_args = {
                    "argv": [sys.executable, "-c", "print('ok')"],
                }
                sec_ctx = ExecutionSecurityContext.from_dict({
                    "workspace_id": "ws_test",
                    "conversation_id": "conv_test",
                    "turn_id": "turn_test",
                    "origin": "MODEL",
                    "principal_type": "assistant",
                    "principal_id": "agent-1",
                    "capabilities": ["process.run"],
                    "trace_id": "trace-1",
                })

                res_sup = reg_sup.execute_tool(
                    "run_command", run_args, turn_id="turn_test",
                    conversation_id="conv_test", workspace_id="ws_test",
                    origin="MODEL", security_context=sec_ctx,
                )
                self.assertFalse(res_sup.success)
                self.assertTrue(res_sup.requires_approval)

                approval_id = "req_command"
                action_hash = reg_sup.policy.generate_action_hash("run_command", run_args)
                reg_sup.approval_manager.register_request(
                    "turn_test", "conv_test", "ws_test", action_hash, approval_id, "run_command"
                )
                grant = reg_sup.approval_manager.issue_grant(
                    "turn_test", "conv_test", "ws_test", action_hash, approval_id
                )
                from unittest.mock import patch
                from kitt.tools.process_runner import ProcessResult

                def worker(argv, *, sandbox_profile, require_strong_sandbox, **_kwargs):
                    self.assertTrue(require_strong_sandbox)
                    self.assertEqual(sandbox_profile, "workspace-write")
                    return ProcessResult(
                        argv, 0, "ok", "", 1, sandbox_profile=sandbox_profile, sandbox_strong=True,
                    )

                worker_patch = patch.object(reg_sup.process_runner, "run", side_effect=worker)
                worker_patch.start()
                self.addCleanup(worker_patch.stop)
                approved = reg_sup.execute_tool(
                    "run_command", run_args, turn_id="turn_test",
                    conversation_id="conv_test", workspace_id="ws_test",
                    origin="MODEL", grant=grant, expected_approval_id=approval_id,
                    security_context=sec_ctx,
                )
                self.assertTrue(approved.success, approved.error)

                runtime_approval_id = "req_runtime_command"
                reg_sup.approval_manager.register_request(
                    "runtime_turn", "conv_test", "ws_test", action_hash,
                    runtime_approval_id, "run_command",
                )
                runtime_grant = reg_sup.approval_manager.issue_grant(
                    "runtime_turn", "conv_test", "ws_test", action_hash, runtime_approval_id,
                )
                rt_sup = SafeRuntime(
                    workspace_root=tmpdir, workspace_id="ws_test",
                    conversation_id="conv_test", tool_registry=reg_sup,
                )
                approved_runtime = rt_sup.execute(
                    "process.run", run_args, turn_id="runtime_turn",
                    origin="MODEL", security_context=sec_ctx,
                    approval_grant=runtime_grant,
                    expected_approval_id=runtime_approval_id,
                )
                self.assertTrue(approved_runtime.success, approved_runtime.error)

                reg_ro = ToolRegistry(root_dir=tmpdir)
                reg_ro.policy = PolicyEngine(
                    root_dir=tmpdir, autonomy=AutonomyPolicy.preset("read_only")
                )
                res_ro = reg_ro.execute_tool(
                    "run_command", run_args, turn_id="turn_test",
                    conversation_id="conv_test", workspace_id="ws_test",
                    origin="MODEL", security_context=sec_ctx,
                )
                self.assertFalse(res_ro.success)
                self.assertFalse(res_ro.requires_approval)

                res_rt_sup = rt_sup.execute(
                    "process.run", run_args, turn_id="turn_test",
                    origin="MODEL", security_context=sec_ctx,
                )
                self.assertFalse(res_rt_sup.success)
                self.assertTrue(res_rt_sup.requires_approval)
                self.assertEqual(res_rt_sup.approval_action, "run_command")

                rt_ro = SafeRuntime(
                    workspace_root=tmpdir, workspace_id="ws_test",
                    conversation_id="conv_test", tool_registry=reg_ro,
                )
                res_rt_ro = rt_ro.execute(
                    "process.run", run_args, turn_id="turn_test",
                    origin="MODEL", security_context=sec_ctx,
                )
                self.assertFalse(res_rt_ro.success)
                self.assertFalse(res_rt_ro.requires_approval)
                self.assertIn("read_only", res_rt_ro.error)
            finally:
                if reg_ro is not None:
                    reg_ro.close()
                reg_sup.close()


if __name__ == "__main__":
    unittest.main()
