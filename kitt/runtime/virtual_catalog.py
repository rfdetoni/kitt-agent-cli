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


# Remote access is deliberately separate from the local metadata catalog.
# Resource URIs are opaque server identifiers, never local paths or URLs to fetch.
_REMOTE_ROOTS = ("kitt://resources/mcp/", "kitt://skills/mcp/")
_REMOTE_SERVER = re.compile(r"[a-z0-9_.-]{1,128}\Z")
_REMOTE_KEY = re.compile(r"[a-f0-9]{64}\Z")


def _remote_path(path):
    for root in _REMOTE_ROOTS:
        if path.startswith(root):
            server, _, key = path[len(root):].partition("/")
            if not _REMOTE_SERVER.fullmatch(server) or server in {".", ".."}:
                raise ValueError("An exact MCP server id is required")
            if key and not _REMOTE_KEY.fullmatch(key):
                raise ValueError("Invalid remote resource identifier")
            return root, server, key
    return None


def is_remote_request(args):
    if not isinstance(args, dict):
        return False
    prefix = args.get("prefix", "")
    paths = args.get("paths", [])
    return (isinstance(prefix, str) and prefix.startswith(_REMOTE_ROOTS)) or (
        isinstance(paths, list) and any(isinstance(path, str) and path.startswith(_REMOTE_ROOTS) for path in paths))


async def _query_remote_client(client, args, root, server):
    if "resources" not in client._server_capabilities:
        raise ValueError("MCP server does not advertise resources")
    resources = await client.list_resources(use_cache=True)
    entries = {}
    for item in resources:
        uri = item.uri
        if not isinstance(uri, str) or not uri or len(uri) > 4096:
            continue
        name = str(item.name or "")[:160]
        skill = name.casefold() == "skill.md" or uri.rsplit("/", 1)[-1].casefold() == "skill.md"
        if root == _REMOTE_ROOTS[1] and not skill:
            continue
        path = root + server + "/" + hashlib.sha256(uri.encode("utf-8")).hexdigest()
        entries[path] = (item, {"path": path,
                               "kind": "remote_skill_document" if skill and root == _REMOTE_ROOTS[1] else "mcp_resource",
                               "name": name, "description": str(item.description or "")[:240],
                               "untrusted": True})
    if args.get("action") == "read":
        results = []
        # Deduplicate repeated paths within a batch, including cache misses.
        for path in dict.fromkeys(args["paths"]):
            pair = entries.get(path)
            if pair is None:
                results.append({"path": path, "error": "Resource not present in server catalog"})
                continue
            item, metadata = pair
            row = dict(metadata)
            body = await client.read_resource(item.uri, use_cache=True)
            data = body.encode("utf-8")
            if len(data) > MAX_BYTES:
                row["error"] = "Resource exceeds 16 KiB"
            else:
                row.update(body=body, sha256=hashlib.sha256(data).hexdigest())
                if len(_encoded(results + [row])) > MAX_BYTES:
                    row.pop("body", None)
                    row["error"] = "Batch byte budget exhausted"
            results.append(row)
        return {"entries": results, "source": "operator_selected_mcp", "untrusted": True,
                "cache_ttl_seconds": 30, "skills_executable": False}
    terms = _terms(args.get("query", ""))
    matches = []
    for path, (_, row) in entries.items():
        score = _rank(terms, row["name"], row["description"])
        if terms and not score:
            continue
        matches.append((-score, path, row))
    offset, limit = args.get("offset", 0), args.get("limit", 10)
    page = nsmallest(offset + limit, matches, key=lambda item: item[:2])[offset:]
    # Long metadata must not expand the total encoded response unboundedly.
    rows = []
    for _, _, row in page:
        if len(_encoded(rows + [row])) > MAX_BYTES:
            break
        rows.append(row)
    next_offset = offset + len(rows)
    return {"entries": rows, "total": len(matches),
            "next_offset": next_offset if rows and next_offset < len(matches) else None,
            "source": "operator_selected_mcp", "untrusted": True,
            "cache_ttl_seconds": 30, "skills_executable": False}


def query_remote_catalog(registry, args, *, security_context, capabilities):
    action = validate_args(args)
    if (security_context is None or security_context.is_path_scoped
            or security_context.principal_type != "USER"
            or CAP_MCP_CALL not in capabilities
            or CAP_MCP_CALL not in security_context.capabilities):
        raise ValueError("Remote VFS requires a full-workspace USER with MCP capability")
    from kitt.security.workspace_file_surface import enabled
    if enabled(getattr(registry, "runtime_config", None)):
        raise ValueError("Remote VFS unavailable in restricted mobile mode")
    manager = getattr(registry, "mcp_manager", None)
    if manager is None:
        raise ValueError("MCP manager unavailable")
    if action == "read":
        parsed = [_remote_path(path) for path in args["paths"]]
        if any(part is None or not part[2] for part in parsed):
            raise ValueError("Remote reads require exact catalog resource paths")
        root, server, _ = parsed[0]
        if any(part[:2] != (root, server) for part in parsed):
            raise ValueError("A remote read batch must target one server and one catalog")
    else:
        parsed = _remote_path(args.get("prefix", ""))
        if parsed is None or parsed[2]:
            raise ValueError("Remote listing requires an exact server prefix")
        root, server, _ = parsed
    if not manager.on_demand_selected(server):
        raise ValueError("Server is not selected for remote VFS")
    from kitt.extensions.errors import MCPError
    try:
        return manager.run_selected_sync(server, lambda client: _query_remote_client(client, args, root, server))
    except MCPError as exc:
        raise ValueError("Remote MCP catalog unavailable") from exc
