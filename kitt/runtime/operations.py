"""Declarative operation authority; importing schemas never loads an executor."""

import os

from kitt.runtime.models import RuntimeOperationSpec
from kitt.runtime.operation_registry import RuntimeOperationRegistry
from kitt.security.capabilities import (
    CAP_ARTIFACT_READ,
    CAP_ARTIFACT_WRITE,
    CAP_BROWSER_READ,
    CAP_WEB_READ,
    CAP_BROWSER_WRITE,
    CAP_CHILD_INSPECT,
    CAP_CHILD_MESSAGE,
    CAP_CHILD_SPAWN,
    CAP_GOAL_MANAGE,
    CAP_MCP_CALL,
    CAP_MEMORY_READ,
    CAP_MEMORY_WRITE,
    CAP_NETWORK_ACCESS,
    CAP_PROCESS_RUN,
    CAP_REPO_READ,
    CAP_REPO_SEARCH,
    CAP_REPO_WRITE,
    CAP_SAFE_COMPUTE,
)


BASE_OPERATION_REGISTRY = RuntimeOperationRegistry(
    {
        "plan.submit": RuntimeOperationSpec("plan.submit", CAP_REPO_READ),
        "plan.inspect": RuntimeOperationSpec("plan.inspect", CAP_REPO_READ),
        "plan.patch": RuntimeOperationSpec("plan.patch", CAP_REPO_READ),
        "plan.next": RuntimeOperationSpec("plan.next", CAP_REPO_READ),
        "plan.checkpoint": RuntimeOperationSpec("plan.checkpoint", CAP_REPO_READ),
        "plan.dispatch": RuntimeOperationSpec("plan.dispatch", CAP_CHILD_SPAWN),
        "plan.dispatch_ready": RuntimeOperationSpec("plan.dispatch_ready", CAP_CHILD_SPAWN),
        "plan.verify": RuntimeOperationSpec("plan.verify", CAP_PROCESS_RUN),
        "repo.read": RuntimeOperationSpec("repo.read", CAP_REPO_READ, "read_file"),
        "re.lab.images": RuntimeOperationSpec("re.lab.images", CAP_REPO_READ),
        "re.lab.analyze": RuntimeOperationSpec(
            "re.lab.analyze",
            CAP_PROCESS_RUN,
            "re_lab_analyze",
            sensitive=True,
            risk_cost=3,
        ),
        "repo.search": RuntimeOperationSpec("repo.search", CAP_REPO_SEARCH, "search"),
        "repo.inspect_symbol": RuntimeOperationSpec(
            "repo.inspect_symbol", CAP_REPO_READ, "read_file"
        ),
        "repo.read_symbol": RuntimeOperationSpec("repo.read_symbol", CAP_REPO_READ, "read_file"),
        "repo.references": RuntimeOperationSpec("repo.references", CAP_REPO_SEARCH, "search"),
        "repo.context_map": RuntimeOperationSpec("repo.context_map", CAP_REPO_SEARCH, "search"),
        "sandbox.python": RuntimeOperationSpec(
            "sandbox.python", CAP_SAFE_COMPUTE, "python_compute"
        ),
        "computer.status": RuntimeOperationSpec("computer.status", CAP_REPO_READ),
        "computer.run": RuntimeOperationSpec(
            "computer.run",
            CAP_PROCESS_RUN,
            "run_command",
            sensitive=True,
        ),
        "sandbox.wasm": RuntimeOperationSpec("sandbox.wasm", CAP_SAFE_COMPUTE, "python_compute"),
        "flow.execute": RuntimeOperationSpec("flow.execute", None, sensitive=False),
        "program.execute": RuntimeOperationSpec("program.execute", None, sensitive=False),
        "program.session.execute": RuntimeOperationSpec(
            "program.session.execute", CAP_REPO_READ, sensitive=False
        ),
        "program.session.get": RuntimeOperationSpec(
            "program.session.get", CAP_REPO_READ, sensitive=False
        ),
        "program.session.clear": RuntimeOperationSpec(
            "program.session.clear", CAP_REPO_READ, sensitive=False
        ),
        "recipe.list": RuntimeOperationSpec("recipe.list", CAP_REPO_READ),
        "recipe.inspect": RuntimeOperationSpec("recipe.inspect", CAP_REPO_READ),
        "recipe.run": RuntimeOperationSpec("recipe.run", CAP_REPO_READ),
        "recipe.preview": RuntimeOperationSpec("recipe.preview", CAP_REPO_READ),
        "recipe.apply": RuntimeOperationSpec(
            "recipe.apply", CAP_REPO_WRITE, "write_file", sensitive=True, risk_cost=2
        ),
        "recipe.rewind": RuntimeOperationSpec(
            "recipe.rewind", CAP_REPO_WRITE, "write_file", sensitive=True, risk_cost=3
        ),
        "review.preview": RuntimeOperationSpec("review.preview", CAP_REPO_READ),
        "review.diff": RuntimeOperationSpec("review.diff", CAP_REPO_READ),
        "review.apply": RuntimeOperationSpec(
            "review.apply", CAP_REPO_WRITE, "write_file", sensitive=True, risk_cost=2
        ),
        "review.rewind": RuntimeOperationSpec(
            "review.rewind", CAP_REPO_WRITE, "write_file", sensitive=True, risk_cost=3
        ),
        "repo.edit_symbol": RuntimeOperationSpec(
            "repo.edit_symbol", CAP_REPO_WRITE, "write_file", sensitive=True, risk_cost=1
        ),
        "artifacts.store": RuntimeOperationSpec(
            "artifacts.store",
            CAP_ARTIFACT_WRITE,
            "artifact_store",
            sensitive=True,
            resume_tool_name="artifact_store",
            risk_cost=1,
        ),
        "artifacts.read": RuntimeOperationSpec(
            "artifacts.read", CAP_ARTIFACT_READ, "artifact_read"
        ),
        "artifacts.search": RuntimeOperationSpec("artifacts.search", CAP_ARTIFACT_READ),
        "artifacts.hydrate": RuntimeOperationSpec("artifacts.hydrate", CAP_ARTIFACT_READ),
        "artifacts.retrieve": RuntimeOperationSpec("artifacts.retrieve", CAP_ARTIFACT_READ),
        "surface.capabilities": RuntimeOperationSpec("surface.capabilities", None),
        "surface.publish": RuntimeOperationSpec("surface.publish", None),
        "surface.patch": RuntimeOperationSpec("surface.patch", None),
        "surface.get": RuntimeOperationSpec("surface.get", None),
        "surface.delete": RuntimeOperationSpec("surface.delete", None),
        "surface.action": RuntimeOperationSpec("surface.action", None),
        "backend.validate": RuntimeOperationSpec("backend.validate", CAP_REPO_READ),
        "backend.plan": RuntimeOperationSpec("backend.plan", CAP_REPO_READ),
        "backend.compile": RuntimeOperationSpec("backend.compile", CAP_REPO_READ),
        "repo.create_directory": RuntimeOperationSpec(
            "repo.create_directory",
            CAP_REPO_WRITE,
            "create_directory",
            sensitive=True,
            resume_tool_name="create_directory",
            risk_cost=1,
        ),
        "patch.apply": RuntimeOperationSpec(
            "patch.apply",
            CAP_REPO_WRITE,
            "apply_patch",
            sensitive=True,
            resume_tool_name="apply_patch",
            risk_cost=1,
        ),
        # Deliberately not routed through the host command classifier.
        # A host-owned autonomous session may run arbitrary argv ONLY inside
        # an independently verified strong sandbox and a scoped workspace.
        "sandbox.run": RuntimeOperationSpec(
            "sandbox.run",
            CAP_PROCESS_RUN,
            sensitive=True,
            risk_cost=3,
            sandbox_profile="workspace-write",
        ),
        "autopilot.checkpoint": RuntimeOperationSpec(
            "autopilot.checkpoint",
            CAP_REPO_WRITE,
            sensitive=True,
            risk_cost=2,
        ),
        "autopilot.diff": RuntimeOperationSpec("autopilot.diff", CAP_REPO_READ),
        "autopilot.rollback": RuntimeOperationSpec(
            "autopilot.rollback",
            CAP_REPO_WRITE,
            sensitive=True,
            risk_cost=4,
        ),
        "autopilot.verify": RuntimeOperationSpec(
            "autopilot.verify",
            CAP_PROCESS_RUN,
            sensitive=True,
            risk_cost=3,
        ),
        "autopilot.publish": RuntimeOperationSpec(
            "autopilot.publish",
            CAP_NETWORK_ACCESS,
            sensitive=True,
            risk_cost=5,
        ),
        "autopilot.transaction.start": RuntimeOperationSpec(
            "autopilot.transaction.start",
            CAP_REPO_WRITE,
            sensitive=True,
            risk_cost=3,
        ),
        "autopilot.transaction.status": RuntimeOperationSpec(
            "autopilot.transaction.status",
            CAP_REPO_READ,
        ),
        "autopilot.transaction.abandon": RuntimeOperationSpec(
            "autopilot.transaction.abandon",
            CAP_REPO_WRITE,
            sensitive=True,
            risk_cost=2,
        ),
        "process.run": RuntimeOperationSpec(
            "process.run",
            CAP_PROCESS_RUN,
            "run_command",
            sensitive=True,
            resume_tool_name="run_command",
            risk_cost=3,
            sandbox_profile="workspace-write",
        ),
        "project.probe_env": RuntimeOperationSpec("project.probe_env", CAP_REPO_READ),
        # Resumed by the host from a checked dependency-blocker receipt only.
        "project.prepare": RuntimeOperationSpec(
            "project.prepare", CAP_PROCESS_RUN, "project.prepare", sensitive=True,
        ),
        "project.build": RuntimeOperationSpec(
            "project.build", CAP_PROCESS_RUN, "run_command", sensitive=True,
            resume_tool_name="run_command", risk_cost=3, sandbox_profile="workspace-write",
        ),
        "project.test": RuntimeOperationSpec(
            "project.test", CAP_PROCESS_RUN, "run_command", sensitive=True,
            resume_tool_name="run_command", risk_cost=3, sandbox_profile="workspace-write",
        ),
        "test.run": RuntimeOperationSpec(
            "test.run",
            CAP_PROCESS_RUN,
            "run_command",
            sensitive=True,
            resume_tool_name="run_command",
            risk_cost=3,
            sandbox_profile="workspace-write",
        ),
        "git.action": RuntimeOperationSpec(
            "git.action",
            CAP_PROCESS_RUN,
            "run_command",
            sensitive=True,
            resume_tool_name="run_command",
            risk_cost=3,
            sandbox_profile="workspace-write",
        ),
        "process.start": RuntimeOperationSpec(
            "process.start",
            CAP_PROCESS_RUN,
            "run_command",
            sensitive=True,
            risk_cost=3,
            sandbox_profile="workspace-write",
        ),
        "process.read": RuntimeOperationSpec(
            "process.read",
            CAP_PROCESS_RUN,
            sensitive=False,
        ),
        "process.stdin": RuntimeOperationSpec(
            "process.stdin",
            CAP_PROCESS_RUN,
            sensitive=True,
        ),
        "process.signal": RuntimeOperationSpec(
            "process.signal",
            CAP_PROCESS_RUN,
            sensitive=True,
        ),
        "process.stop": RuntimeOperationSpec(
            "process.stop",
            CAP_PROCESS_RUN,
            sensitive=True,
        ),
        "process.resume": RuntimeOperationSpec(
            "process.resume",
            CAP_PROCESS_RUN,
            sensitive=True,
        ),
        "agents.list": RuntimeOperationSpec("agents.list", CAP_REPO_READ, sensitive=False),
        "children.spawn": RuntimeOperationSpec(
            "children.spawn",
            CAP_CHILD_SPAWN,
            "child_spawn",
            sensitive=True,
            resume_tool_name="child_spawn",
            risk_cost=2,
        ),
        "children.send": RuntimeOperationSpec("children.send", CAP_CHILD_MESSAGE, sensitive=False),
        "children.inspect": RuntimeOperationSpec(
            "children.inspect", CAP_CHILD_INSPECT, sensitive=False
        ),
        "children.observe": RuntimeOperationSpec(
            "children.observe", CAP_CHILD_INSPECT, sensitive=False
        ),
        "children.passivate": RuntimeOperationSpec(
            "children.passivate", CAP_CHILD_MESSAGE, sensitive=False
        ),
        "children.revive": RuntimeOperationSpec(
            "children.revive", CAP_CHILD_SPAWN, sensitive=False
        ),
        "goal.inspect": RuntimeOperationSpec("goal.inspect", CAP_GOAL_MANAGE, sensitive=False),
        "goal.update": RuntimeOperationSpec(
            "goal.update", CAP_GOAL_MANAGE, "goal_update", sensitive=True
        ),
        "schedule.create": RuntimeOperationSpec(
            "schedule.create", CAP_GOAL_MANAGE, "goal_update", sensitive=True
        ),
        "schedule.list": RuntimeOperationSpec("schedule.list", CAP_GOAL_MANAGE, sensitive=False),
        "schedule.cancel": RuntimeOperationSpec(
            "schedule.cancel", CAP_GOAL_MANAGE, "goal_update", sensitive=True
        ),
        "heartbeat.set": RuntimeOperationSpec(
            "heartbeat.set", CAP_GOAL_MANAGE, "goal_update", sensitive=True
        ),
        "memory.query": RuntimeOperationSpec("memory.query", CAP_MEMORY_READ, sensitive=False),
        "session.search": RuntimeOperationSpec("session.search", CAP_MEMORY_READ, sensitive=False),
        "memory.correct": RuntimeOperationSpec(
            "memory.correct", CAP_MEMORY_WRITE, "memory_save", sensitive=True
        ),
        "memory.concept": RuntimeOperationSpec(
            "memory.concept", CAP_MEMORY_WRITE, "memory_save", sensitive=True
        ),
        "memory.link": RuntimeOperationSpec(
            "memory.link", CAP_MEMORY_WRITE, "memory_save", sensitive=True
        ),
        "harness.refine.prepare": RuntimeOperationSpec(
            "harness.refine.prepare", CAP_MEMORY_WRITE, "memory_save", sensitive=True
        ),
        "harness.refine.apply": RuntimeOperationSpec(
            "harness.refine.apply", CAP_MEMORY_WRITE, "memory_save", sensitive=True
        ),
        "harness.refine.rollback": RuntimeOperationSpec(
            "harness.refine.rollback", CAP_MEMORY_WRITE, "memory_save", sensitive=True
        ),
        "skill.call": RuntimeOperationSpec("skill.call", CAP_REPO_READ, sensitive=False),
        "mcp.call": RuntimeOperationSpec("mcp.call", CAP_MCP_CALL, "mcp_call", sensitive=True),
        "mcp.discover": RuntimeOperationSpec("mcp.discover", CAP_MCP_CALL),
        "mcp.describe": RuntimeOperationSpec("mcp.describe", CAP_MCP_CALL),
        "web.search": RuntimeOperationSpec("web.search", CAP_WEB_READ),
        "web.fetch": RuntimeOperationSpec("web.fetch", CAP_WEB_READ),
        "browser.open": RuntimeOperationSpec("browser.open", CAP_BROWSER_READ),
        "browser.inspect": RuntimeOperationSpec("browser.inspect", CAP_BROWSER_READ),
        "browser.diagnose": RuntimeOperationSpec("browser.diagnose", CAP_BROWSER_READ),
        "browser.screenshot": RuntimeOperationSpec("browser.screenshot", CAP_BROWSER_READ),
        "browser.click": RuntimeOperationSpec(
            "browser.click", CAP_BROWSER_WRITE, "browser.click", sensitive=True, risk_cost=1
        ),
        "browser.type": RuntimeOperationSpec(
            "browser.type", CAP_BROWSER_WRITE, "browser.type", sensitive=True, risk_cost=1
        ),
        "browser.close": RuntimeOperationSpec(
            "browser.close", CAP_BROWSER_WRITE, "browser.close", sensitive=True, risk_cost=1
        ),
        "state.get": RuntimeOperationSpec("state.get", CAP_REPO_READ, sensitive=False),
        "state.set": RuntimeOperationSpec("state.set", CAP_REPO_WRITE, sensitive=False),
        "state.list": RuntimeOperationSpec("state.list", CAP_REPO_READ, sensitive=False),
        "handles.resolve": RuntimeOperationSpec("handles.resolve", None, sensitive=False),
        "repo.definition": RuntimeOperationSpec("repo.definition", CAP_REPO_READ, "read_file"),
        "repo.hover": RuntimeOperationSpec("repo.hover", CAP_REPO_READ, "read_file"),
        "repo.references_semantic": RuntimeOperationSpec(
            "repo.references_semantic", CAP_REPO_SEARCH, "search"
        ),
        "repo.diagnostics": RuntimeOperationSpec("repo.diagnostics", CAP_REPO_READ, "read_file"),
        "repo.call_hierarchy": RuntimeOperationSpec(
            "repo.call_hierarchy", CAP_REPO_SEARCH, "search"
        ),
        "repo.outline": RuntimeOperationSpec("repo.outline", CAP_REPO_READ, "read_file"),
        "repo.list": RuntimeOperationSpec("repo.list", CAP_REPO_READ, "list_files"),
        "repo.write_file": RuntimeOperationSpec(
            "repo.write_file",
            CAP_REPO_WRITE,
            "write_file",
            sensitive=True,
            resume_tool_name="write_file",
            risk_cost=1,
        ),
        "repo.move": RuntimeOperationSpec(
            "repo.move", CAP_REPO_WRITE, "write_file", sensitive=True, risk_cost=1
        ),
        "repo.rename": RuntimeOperationSpec(
            "repo.rename", CAP_REPO_WRITE, "write_file", sensitive=True, risk_cost=1
        ),
        "repo.delete": RuntimeOperationSpec(
            "repo.delete", CAP_REPO_WRITE, "write_file", sensitive=True, risk_cost=4
        ),
        "security.scan": RuntimeOperationSpec("security.scan", CAP_REPO_SEARCH, "search"),
    }
)


OPERATION_REGISTRY = BASE_OPERATION_REGISTRY.extend(
    {
        "runtime.capabilities": RuntimeOperationSpec("runtime.capabilities", None),
        "repo.batch_read": RuntimeOperationSpec("repo.batch_read", CAP_REPO_READ),
        "repo.ref.create": RuntimeOperationSpec("repo.ref.create", CAP_REPO_READ, "read_file"),
        "repo.ref.read": RuntimeOperationSpec("repo.ref.read", CAP_REPO_READ),
        "repo.ref.write": RuntimeOperationSpec(
            "repo.ref.write",
            CAP_REPO_WRITE,
            "write_file",
            sensitive=True,
            risk_cost=1,
        ),
    }
)
OPERATION_SPECS = OPERATION_REGISTRY



_PROJECT_OPERATIONS = frozenset({"project.probe_env", "project.build", "project.test"})


def project_tool_wire_enabled() -> bool:
    """Operator rollout without silently rewriting the frozen default catalog."""
    return os.environ.get("KITT_PROJECT_TOOL_WIRE", "").strip().lower() in {"1", "true", "yes", "on"}


def model_visible_operation_names() -> tuple[str, ...]:
    allow_project = project_tool_wire_enabled()
    return tuple(sorted(
        name for name in OPERATION_SPECS
        if name != "project.prepare" and (allow_project or name not in _PROJECT_OPERATIONS)
    ))
