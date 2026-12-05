"""Read-only logical catalog inspired by MCPFS (https://github.com/openai/mcpfs).

The registry is the live catalog. No connection, tool invocation, filesystem
mount, new database or process is required. Never cache authorization decisions
or tool results. Remote descriptions and schemas remain untrusted data.
"""
from __future__ import annotations

import hashlib
import json
import re
from heapq import nsmallest

from kitt.security.capabilities import CAP_MCP_CALL

ROOT = "kitt://"
MAX_BYTES = 16384
MAX_PATHS = 4
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,256}\Z")
# These descriptions are an index, not a second executable schema or authority.
BUILTINS = {
    "repo.list": "List workspace files and directories",
    "repo.read": "Read workspace file lines",
    "repo.write_file": "Write complete workspace text with host authorization",
    "repo.search": "Search indexed workspace text",
    "repo.graph": "Query indexed dependencies, impact and symbols",
    "repo.batch_read": "Group independent read-only file requests",
    "patch.apply": "Apply a bounded patch with host authorization",
    "mcp.discover": "Discover registered MCP tools",
    "mcp.describe": "Read a registered MCP tool schema",
    "mcp.call": "Invoke a registered MCP tool through host policy",
    "vfs.catalog": "Search or read catalog metadata",
    "memory.query": "Query workspace memory",
    "artifacts.read": "Read an authorized artifact",
}


def validate_args(args):
    if not isinstance(args, dict) or set(args) - {"action", "prefix", "query", "paths", "limit", "offset"}:
        raise ValueError("Invalid VFS arguments")
    action = args.get("action", "list")
    if action not in ("list", "search", "read"):
        raise ValueError("VFS action must be list, search or read")
    for key in ("query", "prefix"):
        if key in args and (not isinstance(args[key], str) or len(args[key]) > 256):
            raise ValueError("Invalid VFS text")
    prefix = args.get("prefix", ROOT)
    if not prefix.startswith(ROOT) or "\\" in prefix or "\x00" in prefix or any(p in (".", "..") for p in prefix[len(ROOT):].split("/")):
        raise ValueError("Invalid VFS prefix")
    for key, maximum in (("limit", 30), ("offset", 10000)):
        if key in args and (type(args[key]) is not int or not (0 if key == "offset" else 1) <= args[key] <= maximum):
            raise ValueError("Invalid VFS pagination")
    if action == "read":
        paths = args.get("paths")
        if (not isinstance(paths, list) or not 1 <= len(paths) <= MAX_PATHS
                or any(not isinstance(p, str) or not p.startswith(ROOT) or len(p) > 400 for p in paths)):
            raise ValueError("Read requires 1..4 exact catalog paths")
    elif "paths" in args:
        raise ValueError("paths is only supported for read")
    return action


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _mcp_entries(registry, scoped=False):
    # Snapshot dictionary references under the GIL; never retain stale entries
    # across calls. Metadata is replaced by registry registration, not mutated.
    for name, meta in getattr(registry, "_custom_tools", {}).copy().items():
        if not isinstance(meta, dict) or not isinstance(name, str):
            continue
        owner = meta.get("owner")
        if not name.startswith("mcp.") or not _NAME.fullmatch(name) or not isinstance(owner, str) or not owner.startswith("mcp:"):
            continue
        if scoped and not meta.get("scope_aware"):
            continue
        yield name, meta


def _terms(query):
    return tuple(dict.fromkeys(re.findall(r"[\w]+", query.casefold())[:16]))


def _rank(terms, path, description):
    if not terms:
        return 0
    name, desc = path.casefold(), description.casefold()
    return sum(3 if term in name else 1 if term in desc else 0 for term in terms)


def relevant_mcp_schemas(registry, query, *, limit=2, max_bytes=4096):
    """Only call after checking the turn's planned MCP authority. Local CPU only."""
    terms = _terms(query)
    if not terms:
        return []
    ranked = []
    for name, meta in _mcp_entries(registry):
        score = _rank(terms, name, str(meta.get("description") or "")[:240])
        if score:
            ranked.append((-score, name, meta))
    found = []
    for _, name, meta in nsmallest(min(8, max(1, limit * 4)), ranked, key=lambda item: item[:2]):
        schema = meta.get("args")
        if not isinstance(schema, dict):
            continue
        item = {"tool_name": name, "input_schema": schema}
        try:
            if len(_encoded(found + [item])) > max_bytes:
                continue
        except (TypeError, ValueError, RecursionError):
            continue
        found.append(item)
        if len(found) >= limit:
            break
    return found


def query_catalog(registry, args, *, capabilities, operations, scoped=False, skill_manager=None):
    action = validate_args(args)
    prefix = args.get("prefix", ROOT)
    allowed = set(operations)
    entries = {}
    bodies = {}
    for name, desc in BUILTINS.items():
        if name in allowed:
            path = ROOT + "tools/builtin/" + name
            entries[path] = {"path": path, "kind": "operation", "description": desc, "operation": name}
    if CAP_MCP_CALL in capabilities:
        for name, meta in _mcp_entries(registry, scoped):
            path = ROOT + "tools/mcp/" + name
            entries[path] = {"path": path, "kind": "mcp_tool", "description": str(meta.get("description") or "")[:240],
                             "operation": "mcp.call", "tool_name": name, "untrusted": True}
            bodies[path] = meta.get("args")
    manager = skill_manager if skill_manager is not None else getattr(registry, "skill_manager", None)
    wants_skills = (action == "read" and any(p.startswith(ROOT + "skills/") for p in args["paths"])) or (
        action != "read" and (prefix.startswith(ROOT + "skills") or (ROOT + "skills/").startswith(prefix)))
    if manager is not None and not scoped and wants_skills:
        for skill in manager.list_skills():
            if not skill.trusted or not _NAME.fullmatch(skill.name):
                continue
            path = ROOT + "skills/" + skill.name + "/SKILL.md"
            entries[path] = {"path": path, "kind": "skill", "description": str(skill.description)[:240], "untrusted": True}
            bodies[path] = skill.skill_md_content
    if action == "read":
        results = []
        for path in args["paths"]:
            entry = entries.get(path)
            if entry is None:
                results.append({"path": path, "error": "Unavailable catalog entry"})
                continue
            row = dict(entry)
            if path in bodies:
                body = bodies[path]
                try:
                    encoded = _encoded(body)
                    if len(encoded) > MAX_BYTES:
                        row["error"] = "Descriptor exceeds 16 KiB; use its existing dedicated reader"
                    else:
                        row["sha256"] = hashlib.sha256(encoded).hexdigest()
                        row["body"] = body
                    if len(_encoded(results + [row])) > MAX_BYTES:
                        row.pop("body", None)
                        row["error"] = "Batch byte budget exhausted; read individually"
                except (TypeError, ValueError, RecursionError):
                    row["error"] = "Invalid descriptor"
            results.append(row)
        return {"entries": results, "source": "live_local_catalog", "invocations": 0}
    query = args.get("query", "").strip()
    terms = _terms(query)
    matches = []
    for path, entry in entries.items():
        if not path.startswith(prefix):
            continue
        score = _rank(terms, path, entry["description"])
        if query and not score:
            continue
        matches.append((-score, path, entry))
    offset, limit = args.get("offset", 0), args.get("limit", 10)
    page = nsmallest(offset + limit, matches, key=lambda item: item[:2])[offset:]
    next_offset = offset + len(page)
    return {"entries": [entry for _, _, entry in page], "total": len(matches),
            "next_offset": next_offset if next_offset < len(matches) else None,
            "source": "live_local_catalog", "invocations": 0}
