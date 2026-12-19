"""Offline shell-facing code navigation; reuses the repository index."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys



def add_code_parser(subparsers, common):
    parser = subparsers.add_parser("code", parents=[common], help="Explore code without model requests")
    actions = parser.add_subparsers(dest="code_action", required=True)
    for action in ("map", "find", "signature", "show", "upstream", "downstream", "impact", "tests", "context"):
        child = actions.add_parser(action, parents=[common])
        # Common options suppress defaults after subcommand.
        child.add_argument("query", nargs="?" if action in {"map", "impact"} else None)
        child.add_argument("--path", default="")
        child.add_argument("--limit", type=int, default=40)
        child.add_argument("--depth", type=int, default=2)
        if action == "impact":
            child.add_argument("--diff", action="store_true")
        elif action == "context":
            child.add_argument("--budget", type=int, default=2048)


def _changed_paths(index):
    process = subprocess.run(
        ["git", "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z", "HEAD", "--"],
        cwd=index.root_path, capture_output=True, timeout=3, check=True,
    )
    return [path for path in process.stdout.decode("utf-8", errors="replace").split("\0") if path][:100]


def compact_rows(rows):
    """Avoid transmitting internal SQLite IDs and redundant names/hashes."""
    result = []
    for row in rows:
        if "source" in row:
            result.append({
                "from": f'{row["source_path"]}::{row["source"]}',
                "to": f'{row["target_path"]}::{row["target"]}',
                "line": row["start_line"], "signature": row["signature"],
                "depth": row["depth"], "confidence": row["confidence"],
            })
        elif "qualified_name" in row:
            item = {key: row[key] for key in (
                "path", "qualified_name", "kind", "signature", "start_line", "end_line"
            )}
            # Name is retained only when qualification differs.
            if row["name"] != row["qualified_name"]:
                item["name"] = row["name"]
            for key in ("content", "content_omitted"):
                if key in row:
                    item[key] = row[key]
            result.append(item)
        else:
            result.append(row)
    return result


def handle_code(args) -> int:
    from kitt.domain.tokens import TokenCounter
    from kitt.index.repository import RepositoryIndex

    try:
        action = args.code_action
        query = args.query or ""
        limit = max(1, min(args.limit, 100))
        with RepositoryIndex(args.root, in_memory=args.no_history) as index:
            if action == "context":
                from kitt.context_engine.engine import ContextEngine
                from kitt.context.rag.config import RagConfig
                budget = max(1, min(args.budget, 16000))
                with ContextEngine(index, rag_config=RagConfig()) as engine:
                    blocks = engine.get_relevant_context(query, max_tokens=budget, root_dir=args.root)
                    # Do not slice JSON evidence or emit a pack over the requested
                    # limit. Retry locally with an adjusted evidence budget once.
                    text = "\n".join(block.content for block in blocks)
                    cost = TokenCounter.count_tokens(text)
                    if cost > budget:
                        blocks = engine.get_relevant_context(
                            query, max_tokens=max(0, budget - (cost - budget) - 64),
                            root_dir=args.root,
                        )
                        text = "\n".join(block.content for block in blocks)
                    if TokenCounter.count_tokens(text) > budget:
                        print("Context budget too small for serialized evidence", file=sys.stderr)
                        return 2
                    print(text)
                return 0
            stats = index.build_or_update()
            path = index.workspace_fs.relative(args.path) if args.path else ""
            if action == "map":
                rows = (index.symbol_signatures(query, path, limit) if query or path
                        else (index.repository_map(mode="workspace", limit=limit)
                              or index.repository_map(mode="module", limit=limit)))
            elif action in {"find", "signature"}:
                rows = index.symbol_signatures(query, path, limit, exact=action == "signature")
                if action == "signature":
                    normalized = query.replace("::", ".")
                    rows = [r for r in rows if normalized in (r["name"], r["qualified_name"])]
            elif action == "show":
                rows = index.symbol_body(query, path)[:limit]
            elif action in {"upstream", "downstream", "impact", "tests"}:
                direction = action if action in {"upstream", "downstream"} else "upstream"
                if action == "impact" and args.diff:
                    paths = _changed_paths(index)
                    rows = []
                    for changed in paths:
                        if len(rows) >= limit:
                            break
                        related = index.symbol_graph(path=changed, direction=direction,
                                                     depth=args.depth, limit=limit-len(rows))
                        rows.extend(related or [{"path": changed, "status": "no current call edges"}])
                else:
                    if not query and not path:
                        raise ValueError("symbol or --path required")
                    rows = index.symbol_graph(query, path=path, direction=direction,
                                              depth=args.depth, limit=limit)
                if action == "tests":
                    rows = [r for r in rows if "test" in r["path"].lower()
                            or r["name"].startswith("test")]
            else:
                raise ValueError("unknown code action")
            print(json.dumps({"state": stats.get("state", "UNKNOWN"),
                              "resolution": "syntactic/inferred", "results": compact_rows(rows[:limit])},
                             ensure_ascii=True, separators=(",", ":")))
        return 0
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"Code navigation: {exc}", file=sys.stderr)
        return 2
