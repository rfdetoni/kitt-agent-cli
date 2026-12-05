"""Restricted, explicitly approved workspace file surface for mobile clients."""
from pathlib import Path

OPERATIONS = ("repo.list", "repo.read", "repo.write_file", "repo.graph", "repo.batch_read", "vfs.catalog")
TOOLS = ("list_files", "read_file", "write_file", "kitt_runtime")
_MAX_BYTES = 256 * 1024


def enabled(config):
    return getattr(config, "workspace_file_tools_only", False) is True


def file_target(root, path, *, directory=False):
    if directory and path in ("", "."):
        return Path(root).resolve()
    if not isinstance(path, str) or not path or len(path) > 1024:
        raise ValueError("A workspace-relative file path is required")
    if "\\" in path or ":" in path or path.startswith("/"):
        raise ValueError("Only workspace-relative paths are allowed")
    parts = path.split("/")
    if any(not part or part.startswith(".") or "\x00" in part for part in parts):
        raise ValueError("Hidden, parent and ambiguous paths are forbidden")
    root = Path(root).resolve()
    target = root
    for part in parts:
        target = target / part
        if target.is_symlink():
            raise ValueError("Symbolic links are forbidden in this file surface")
    target.resolve().relative_to(root)
    return target


def validate_operation(root, operation, args):
    if operation not in OPERATIONS:
        raise ValueError("Operation unavailable in workspace-only profile")
    if not isinstance(args, dict):
        raise ValueError("Arguments must be an object")
    if operation == "vfs.catalog":
        from kitt.runtime.virtual_catalog import validate_args
        validate_args(args)
        return
    if operation == "repo.batch_read":
        calls = args.get("calls")
        if set(args) != {"calls"} or not isinstance(calls, list) or not 1 <= len(calls) <= 4:
            raise ValueError("Mobile batch requires 1..4 independent reads")
        for call in calls:
            if not isinstance(call, dict) or set(call) != {"id", "operation", "arguments"} or call["operation"] not in ("repo.read", "repo.list"):
                raise ValueError("Mobile batch permits only list/read")
            validate_operation(root, call["operation"], call["arguments"])
        return
    if operation == "repo.graph":
        from kitt.index.knowledge_graph import validate_args
        validate_args(args)
        return
    allowed = {
        "repo.list": {"path", "depth", "limit", "max_entries"},
        "repo.read": {"path", "start_line", "end_line"},
        "repo.write_file": {"path", "content"},
    }[operation]
    if set(args) - allowed:
        raise ValueError("Unsupported argument in workspace-only profile")
    file_target(root, args.get("path", ""), directory=operation == "repo.list")
    if operation == "repo.write_file":
        content = args.get("content")
        if not isinstance(content, str) or len(content.encode("utf-8")) > _MAX_BYTES:
            raise ValueError("Write requires complete UTF-8 content of at most 256 KiB")


def validate_tool(root, name, args):
    if name == "kitt_runtime":
        if set(args) - {"operation", "arguments"}:
            raise ValueError("Unsupported runtime envelope")
        validate_operation(root, args.get("operation"), args.get("arguments", {}))
    else:
        operation = {"list_files": "repo.list", "read_file": "repo.read",
                     "write_file": "repo.write_file"}.get(name)
        validate_operation(root, operation, args)


def observe_write_target(root, args):
    """Classify a write using a bounded, pre-execution observation."""
    validate_operation(root, "repo.write_file", args)
    target = file_target(root, args["path"])
    try:
        with target.open("rb") as stream:
            previous = stream.read(_MAX_BYTES + 1)
    except FileNotFoundError:
        return "created"
    except OSError:
        return "verified"
    return "unchanged" if previous == args["content"].encode("utf-8") else "modified"


def verify_write(root, args):
    validate_operation(root, "repo.write_file", args)
    path = file_target(root, args["path"])
    expected = args["content"].encode("utf-8")
    with path.open("rb") as stream:
        observed = stream.read(_MAX_BYTES + 1)
    if observed != expected:
        raise ValueError("Written content does not match the approved content")
    return {"path": args["path"], "bytes": len(observed), "verified": True}
