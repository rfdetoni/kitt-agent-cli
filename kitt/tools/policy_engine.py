from __future__ import annotations

import hashlib
import json
import shlex
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from kitt.domain.entities import Permission
from kitt.security.action_review import ActionReviewBroker, ActionReviewResult
from kitt.security.risk_budget import (
    RiskBudgetLedger,
    RiskBudgetReservation,
    is_automatic_origin,
    tool_risk_cost,
)
from kitt.tools.path_policy import WorkspacePathPolicy


class CommandRequest:
    executable: str
    argv: List[str]
    cwd: Path
    purpose: str = ""


class PolicyEngine:
    """Conservative policy engine; only demonstrably read-only commands auto-ALLOW."""

    DISALLOWED_SHELL_COMMANDS = {
        "cat", "find", "sudo", "chmod", "chown", "dd", "mkfs",
        "curl", "wget", "nc", "netcat", "rm",
    }
    DISALLOWED_PROCESS_EXECUTABLES = frozenset({
        "sh", "bash", "zsh", "fish", "dash", "cmd", "cmd.exe",
        "powershell", "powershell.exe", "pwsh", "pwsh.exe",
    })
    OPAQUE_INTERPRETER_EVAL_FLAGS = {
        "python": frozenset({"-c"}),
        "python3": frozenset({"-c"}),
        "python.exe": frozenset({"-c"}),
        "node": frozenset({"-e", "--eval", "-p", "--print"}),
        "node.exe": frozenset({"-e", "--eval", "-p", "--print"}),
    }
    DENIED_GIT_FLAGS = {
        "--no-index", "-C", "-c", "--git-dir", "--work-tree", "--exec-path",
        "--config-env",
    }
    _SAFE_GIT_STATUS_FLAGS = {
        "--short", "-s", "--porcelain", "--porcelain=v1", "--porcelain=v2",
        "--branch", "-b", "--show-stash", "--no-renames",
    }
    _SAFE_GIT_DIFF_FLAGS = {
        "--stat", "--numstat", "--shortstat", "--name-only", "--name-status",
        "--check", "--summary", "--patch", "-p", "-U0", "--no-ext-diff",
        "--no-textconv", "--no-renames",
    }
    _SAFE_GIT_LOG_FLAGS = {
        "--oneline", "--decorate", "--no-decorate", "--stat", "--shortstat",
        "--name-only", "--name-status", "--no-patch",
    }

    def __init__(
        self,
        root_dir: str = ".",
        autonomy: Optional[Any] = None,
        approval_manager: Optional[Any] = None,
    ):
        from kitt.core.autonomy_policy import AutonomyPolicy
        self.root_path = Path(root_dir).resolve()
        self.path_policy = WorkspacePathPolicy(root_dir=root_dir)
        self.autonomy = autonomy or AutonomyPolicy.preset("supervised")
        self.approval_manager = approval_manager
        self._allowed_custom_tools: Set[str] = set()
        self._read_only_custom_tools: Set[str] = set()
        self.risk_budget = RiskBudgetLedger()
        self.action_reviewer = ActionReviewBroker()

    def reserve_automatic_action(
        self,
        tool_name: str,
        *,
        turn_id: str,
        conversation_id: str,
        origin: str = "MODEL",
        risk_cost: int | None = None,
    ) -> RiskBudgetReservation:
        cost = tool_risk_cost(tool_name) if risk_cost is None else max(0, int(risk_cost))
        from kitt.core.autonomy_policy import AutonomyPolicy

        level = str(getattr(self.autonomy, "level", "supervised") or "supervised")
        try:
            defaults = AutonomyPolicy.preset(level)
        except ValueError:
            defaults = AutonomyPolicy.preset("supervised")
        max_actions = int(
            getattr(
                self.autonomy,
                "max_auto_actions_per_turn",
                defaults.max_auto_actions_per_turn,
            )
            or 0
        )
        max_risk = int(
            getattr(
                self.autonomy,
                "max_auto_risk_per_turn",
                defaults.max_auto_risk_per_turn,
            )
            or 0
        )
        if cost == 0 or not is_automatic_origin(origin):
            return RiskBudgetReservation(
                True,
                False,
                str(turn_id or "default_turn"),
                str(conversation_id or "default_conv"),
                cost,
                0,
                0,
                max_actions,
                max_risk,
                "explicit-or-zero-risk",
            )
        return self.risk_budget.reserve(
            turn_id=turn_id,
            conversation_id=conversation_id,
            risk_cost=cost,
            max_actions=max_actions,
            max_risk=max_risk,
        )

    def review_ask_action(
        self,
        tool_name: str,
        args: dict | None,
        *,
        permission: str,
        origin: str,
        sandbox_strong: bool = False,
        network_requested: bool = False,
        control_plane_elevation: bool = False,
    ) -> ActionReviewResult:
        from kitt.core.autonomy_policy import AutonomyPolicy

        level = str(getattr(self.autonomy, "level", "supervised") or "supervised")
        try:
            defaults = AutonomyPolicy.preset(level)
        except ValueError:
            defaults = AutonomyPolicy.preset("supervised")
        enabled = bool(
            getattr(
                self.autonomy,
                "auto_review_enabled",
                defaults.auto_review_enabled,
            )
        )
        command_classification = ""
        if tool_name == "run_command":
            command_classification = self.evaluate_argv((args or {}).get("argv"))
        return self.action_reviewer.review(
            tool_name=tool_name,
            permission=permission,
            origin=origin,
            auto_review_enabled=enabled,
            command_classification=command_classification,
            sandbox_strong=sandbox_strong,
            network_requested=network_requested,
            control_plane_elevation=control_plane_elevation,
        )

    def allow_custom_tool(
        self,
        tool_name: str,
        *,
        model_read_only: bool = False,
    ) -> None:
        self._allowed_custom_tools.add(tool_name)
        if model_read_only:
            self._read_only_custom_tools.add(tool_name)
        else:
            self._read_only_custom_tools.discard(tool_name)

    def disallow_custom_tool(self, tool_name: str) -> None:
        self._allowed_custom_tools.discard(tool_name)
        self._read_only_custom_tools.discard(tool_name)

    def _evaluate_tool_base(
        self,
        tool_name: str,
        args: dict | None = None,
        origin: str = "MODEL",
    ) -> Permission:
        args = args or {}
        if tool_name in self._allowed_custom_tools:
            if (
                origin == "MODEL"
                and tool_name in self._read_only_custom_tools
            ):
                return "ALLOW"
            return "ALLOW" if origin == "SAFE_RUNTIME_BROKER" else "ASK"

        read_tools = {
            "list_files", "search", "read_file", "repository_map",
            "git_status", "git_diff", "python_compute", "artifact_list",
            "artifact_read",
        }
        # A host UI click only records a registered semantic action. It carries
        # no executable payload; SafeRuntime still validates scope and action.
        if (
            origin == "USER"
            and tool_name == "kitt_runtime"
            and args.get("operation") == "surface.action"
        ):
            return "ALLOW"
        if origin == "MODEL":
            if tool_name == "kitt_runtime" or tool_name in read_tools:
                return "ALLOW"
            # A fixed, isolated Ghidra host operation follows the user's
            # existing process autonomy preference. It is NOT a Docker shell:
            # SafeRuntime admits only source/resume IDs and root principals.
            if tool_name == "re_lab_analyze":
                return ("ALLOW" if getattr(self.autonomy, "allow_run_command_auto", False)
                        else "ASK")
            if tool_name == "run_command":
                decision = self.evaluate_argv(args.get("argv"))
                if decision == "DENY":
                    return "DENY"
                return (
                    "ALLOW"
                    if getattr(self.autonomy, "allow_run_command_auto", False)
                    else "ASK"
                )
            return "ASK"

        if tool_name in read_tools | {
            "artifact_store", "goal_create", "goal_add_gate", "queue_input",
            "child_spawn", "harness_remember",
        }:
            return "ALLOW"
        if tool_name in {"apply_patch", "write_file", "create_directory"}:
            return "ASK"
        if tool_name == "run_command":
            decision = self.evaluate_command(str(args.get("command", "")).strip())
            if decision == "DENY":
                return "DENY"
            return (
                "ALLOW"
                if getattr(self.autonomy, "allow_run_command_auto", False)
                else "ASK"
            )
        return "ASK"

    def evaluate_tool(
        self,
        tool_name: str,
        args: dict | None = None,
        origin: str = "MODEL",
        conversation_id: str | None = None,
        *,
        workspace_id: str | None = None,
        executable_identity: str | None = None,
    ) -> Permission:
        args = args or {}
        if getattr(self, "workspace_file_tools_only", False):
            from kitt.security.workspace_file_surface import validate_tool
            try:
                validate_tool(self.root_path, tool_name, args)
            except (ValueError, OSError, TypeError):
                return "DENY"
            is_write = tool_name == "write_file" or (
                tool_name == "kitt_runtime" and args.get("operation") == "repo.write_file"
            )
            if is_write:
                level = getattr(self.autonomy, "level", "supervised")
                if level == "read_only":
                    return "DENY"
                if tool_name == "write_file":
                    if level == "autonomous" and getattr(self.autonomy, "allow_file_write_auto", False):
                        # Continue through the normal remembered-denial and base policy checks.
                        pass
                    else:
                        return "ASK"
        if getattr(self.autonomy, "level", "supervised") == "read_only":
            if tool_name in {"apply_patch", "write_file", "create_directory", "run_command", "child_spawn", "child"}:
                return "DENY"

        if tool_name == "run_command":
            argv = args.get("argv")
            command_decision = self.evaluate_argv(argv)
            if command_decision == "DENY":
                return "DENY"
            if self.approval_manager:
                remembered = self.approval_manager.check_remembered(
                    tool_name, None, conversation_id,
                    workspace_id=workspace_id,
                    executable_identity=executable_identity,
                )
                if remembered in {"allow", "deny"}:
                    return "ALLOW" if remembered == "allow" else "DENY"
            # Repository autonomy is user-owned; model commands cannot change it.
            return "ALLOW" if getattr(self.autonomy, "allow_run_command_auto", False) else "ASK"

        if self.approval_manager and tool_name in {"apply_patch", "write_file", "create_directory"}:
            path = args.get("path") or args.get("file")
            remembered = self.approval_manager.check_remembered(
                tool_name,
                path,
                conversation_id,
                workspace_id=workspace_id,
                executable_identity=executable_identity,
            )
            if remembered in {"allow", "deny"}:
                return "ALLOW" if remembered == "allow" else "DENY"

        base = self._evaluate_tool_base(tool_name, args, origin)
        if base != "ASK":
            return base
        return self._autonomy_downgrade(tool_name, args, base)

    def _autonomy_downgrade(
        self,
        tool_name: str,
        args: dict,
        base: Permission,
    ) -> Permission:
        if tool_name in {"apply_patch", "write_file", "create_directory"} and getattr(
            self.autonomy, "allow_file_write_auto", False
        ):
            return "ALLOW"
        if tool_name == "run_command":
            argv = args.get("argv")
            command_decision = self.evaluate_argv(argv)
            if command_decision == "DENY":
                return "DENY"
            if getattr(self.autonomy, "allow_run_command_auto", False):
                return "ALLOW"
            return "ASK"
        if tool_name in {"child_spawn", "child"} and getattr(
            self.autonomy, "allow_child_spawn_auto", True
        ):
            return "ALLOW"
        return base

    def evaluate_command_request(self, req: CommandRequest) -> Permission:
        return self.evaluate_argv(req.argv)

    def _requires_explicit_approval_argv(self, argv: Any) -> bool:
        if not isinstance(argv, (list, tuple)) or not argv:
            return False
        executable = Path(str(argv[0])).name.lower()
        eval_flags = self.OPAQUE_INTERPRETER_EVAL_FLAGS.get(executable, ())
        if not eval_flags:
            return False
        return any(
            arg in eval_flags
            or (arg.startswith("--eval=") and "--eval" in eval_flags)
            for arg in argv[1:]
            if isinstance(arg, str)
        )

    def _path_arg_safe(self, arg: str) -> bool:
        if arg.startswith(("/", "..", "~")):
            safe, _, _ = self.path_policy.validate_path(arg)
            return bool(safe)
        return True

    @staticmethod
    def _has_unquoted_shell_operator(command: str) -> bool:
        quote = ""
        escaped = False
        for char in command:
            if escaped:
                escaped = False
            elif char == "\\" and quote != "'":
                escaped = True
            elif quote:
                if char == quote:
                    quote = ""
            elif char in {"'", '"'}:
                quote = char
            elif char in ";&|`$\n":
                return True
        return False

    def _find_readonly(self, argv: list[str]) -> Permission:
        roots: list[str] = []
        saw_predicate = False
        index = 1
        while index < len(argv):
            arg = argv[index]
            if not saw_predicate and not arg.startswith("-"):
                roots.append(arg)
                index += 1
                continue
            if arg == "-type" and index + 1 < len(argv) and argv[index + 1] in set("bcdpfls"):
                saw_predicate = True
                index += 2
                continue
            if arg in {"-maxdepth", "-mindepth"} and index + 1 < len(argv) and argv[index + 1].isdigit():
                saw_predicate = True
                index += 2
                continue
            if arg in {"-name", "-iname", "-path", "-ipath"} and index + 1 < len(argv):
                saw_predicate = True
                index += 2
                continue
            if arg in {"-print", "-print0", "-xdev", "-mount"}:
                saw_predicate = True
                index += 1
                continue
            return "DENY"
        if not roots or not saw_predicate:
            return "DENY"
        return (
            "ASK"
            if all(self.path_policy.validate_path(root)[0] for root in roots)
            else "DENY"
        )

    @classmethod
    def _git_readonly(cls, argv: list[str]) -> Permission:
        if len(argv) < 2:
            return "DENY"
        for arg in argv[1:]:
            if arg in cls.DENIED_GIT_FLAGS or any(
                arg.startswith(flag + "=") for flag in cls.DENIED_GIT_FLAGS
            ):
                return "DENY"
            if arg in {"--ext-diff", "--textconv", "--output"} or arg.startswith("--output="):
                return "DENY"

        subcmd = argv[1].lower()
        args = argv[2:]

        if subcmd == "status":
            for arg in args:
                if arg == "--":
                    continue
                if arg.startswith("--untracked-files="):
                    if arg.split("=", 1)[1] not in {"no", "normal", "all"}:
                        return "ASK"
                    continue
                if arg.startswith("-") and arg not in cls._SAFE_GIT_STATUS_FLAGS:
                    return "ASK"
            return "ALLOW"

        if subcmd == "diff":
            pathspec = False
            for arg in args:
                if arg == "--":
                    pathspec = True
                    continue
                if pathspec:
                    continue
                if arg.startswith("-U") and arg[2:].isdigit():
                    continue
                if arg.startswith("-") and arg not in cls._SAFE_GIT_DIFF_FLAGS:
                    return "ASK"
            return "ALLOW"

        if subcmd == "log":
            for arg in args:
                if arg.startswith("-n") and arg[2:].isdigit():
                    continue
                if arg.startswith("--max-count=") and arg.split("=", 1)[1].isdigit():
                    continue
                if arg.startswith("-") and arg not in cls._SAFE_GIT_LOG_FLAGS:
                    return "ASK"
            return "ALLOW"

        if subcmd == "branch":
            if not args or args == ["--show-current"] or args == ["--list"]:
                return "ALLOW"
            return "ASK"

        if subcmd in {"push", "reset", "clean"}:
            return "DENY"
        return "ASK"

    def evaluate_argv(self, argv: Any) -> Permission:
        if (
            not isinstance(argv, (list, tuple))
            or not argv
            or not all(isinstance(arg, str) and arg and "\x00" not in arg for arg in argv)
        ):
            return "DENY"
        if sum(len(arg) for arg in argv) > 65536:
            return "DENY"

        argv = list(argv)
        executable = Path(argv[0]).name.lower()
        if executable == "rtk":
            if len(argv) > 1 and argv[1] == "proxy":
                argv = argv[2:]
            else:
                argv = argv[1:]
            if not argv:
                return "DENY"
            executable = Path(argv[0]).name.lower()

        if executable in self.DISALLOWED_PROCESS_EXECUTABLES:
            return "DENY"
        if self._requires_explicit_approval_argv(argv):
            # Inline interpreter payloads are opaque to the argv policy. They
            # require approval in supervised/balanced mode. evaluate_tool applies
            # the user's explicit autonomous process permission after hard DENY.
            return "ASK"
        if any(not self._path_arg_safe(arg) for arg in argv[1:] if not arg.startswith("-")):
            return "DENY"

        if executable == "find":
            return self._find_readonly(argv)
        if executable in self.DISALLOWED_SHELL_COMMANDS:
            return "DENY"

        if executable == "git":
            # Git's -C selects an existing workspace directory. Reapply the
            # same subcommand policy after stripping -C: read-only commands
            # remain ALLOW and mutations still require autonomy/approval.
            if len(argv) >= 4 and argv[1] == "-C":
                target = Path(argv[2])
                if (
                    target.is_absolute()
                    or not argv[2].strip()
                    or argv[2].startswith("-")
                    or ".." in target.parts
                    or "\\x00" in argv[2]
                ):
                    return "DENY"
                allowed, resolved, _ = self.path_policy.validate_path(argv[2])
                if not allowed or resolved is None or not resolved.is_dir():
                    return "DENY"
                # The nested policy keeps push/reset/clean and dangerous Git
                # global flags denied regardless of workspace autonomy.
                return self._git_readonly(["git", *argv[3:]])
            return self._git_readonly(argv)
        if executable in {"pwd"} and len(argv) == 1:
            return "ALLOW"
        if executable in {"rg", "grep", "ls"}:
            return "ASK"
        if executable in {
            "python", "python3", "pytest", "npm", "bun", "node", "mvn",
            "gradle", "cargo", "go", "java",
        }:
            return "ASK"
        return "ASK"

    def evaluate_command(self, command: str) -> Permission:
        """Evaluate a textual command for non-runtime callers.

        Model-facing process.run is argv-only; this helper remains for internal
        callers that already possess a trusted command string.
        """
        if not command or self._has_unquoted_shell_operator(command):
            return "DENY"
        try:
            argv = shlex.split(command)
        except Exception:
            return "DENY"
        return self.evaluate_argv(argv)

    @staticmethod
    def generate_action_hash(tool_name: str, args: Dict[str, Any]) -> str:
        serialized = f"{tool_name}:{json_serialize(args)}"
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def json_serialize(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True)
