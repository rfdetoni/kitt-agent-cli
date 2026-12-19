"""Bounded, signature-first projections over the existing repository index.

No separate database or repository scan. Targets are resolved on demand, so
renames/deletions don't leave stale IDs. Name-based edges are always inferred.
"""
from __future__ import annotations

from collections import deque
import sqlite3

_COLUMNS = """s.symbol_id, f.path, s.name, s.qualified_name, s.kind,
              s.signature, s.start_line, s.end_line, s.symbol_hash"""
_JOIN = "JOIN files f ON f.file_id=s.file_id"


def symbols(conn: sqlite3.Connection, query: str = "", path: str = "",
            limit: int = 50, *, exact: bool = False) -> list[dict]:
    limit = max(1, min(int(limit), 100))
    query = query.replace("::", ".")[:512]
    conditions = []
    params = []
    if path:
        conditions.append("f.path=?")
        params.append(path)
    if query:
        if exact:
            conditions.append("(s.name=? OR s.qualified_name=?)")
        else:
            # Literal matching: % and _ are not wildcards.
            conditions.append("(instr(lower(s.name),lower(?))>0 OR instr(lower(s.qualified_name),lower(?))>0)")
        params.extend((query, query))
    where = " AND ".join(conditions) or "1"
    rows = conn.execute(
        f"""SELECT {_COLUMNS} FROM symbols s {_JOIN} WHERE {where}
        ORDER BY CASE WHEN s.qualified_name=? THEN 0 WHEN s.name=? THEN 1 ELSE 2 END,
                 f.path,s.start_line,s.symbol_id LIMIT ?""",
        (*params, query, query, limit),
    )
    return [dict(row) for row in rows]


def neighbors(conn: sqlite3.Connection, symbol: dict, direction: str,
              limit: int) -> list[dict]:
    # Avoid join explosions by applying a bounded set of distinct target
    # names before resolving them. Multiple matching definitions are allowed,
    # explicitly inferred; never choose an arbitrary overload as authoritative.
    if direction == "downstream":
        rows = conn.execute(
            f"""SELECT DISTINCT {_COLUMNS} FROM symbols s {_JOIN}
            JOIN (SELECT DISTINCT target_name FROM refs
                  WHERE source_symbol_id=? AND kind='call'
                  ORDER BY target_name LIMIT ?) r
              ON s.name=r.target_name OR s.qualified_name=r.target_name
            ORDER BY f.path,s.start_line,s.symbol_id LIMIT ?""",
            (symbol["symbol_id"], limit, limit),
        )
    elif direction == "upstream":
        rows = conn.execute(
            f"""SELECT DISTINCT {_COLUMNS} FROM symbols s {_JOIN}
            JOIN (SELECT DISTINCT source_symbol_id FROM refs
                  WHERE kind='call' AND target_name IN (?,?)
                  AND source_symbol_id IS NOT NULL
                  ORDER BY source_symbol_id LIMIT ?) r ON r.source_symbol_id=s.symbol_id
            ORDER BY f.path,s.start_line,s.symbol_id LIMIT ?""",
            (symbol["name"], symbol["qualified_name"], limit, limit),
        )
    else:
        raise ValueError("invalid graph direction")
    return [dict(row) for row in rows]


def traverse(conn: sqlite3.Connection, roots: list[dict], direction: str,
             depth: int = 1, limit: int = 50) -> list[dict]:
    if direction not in {"upstream", "downstream", "both"}:
        raise ValueError("invalid graph direction")
    depth = max(0, min(int(depth), 4))
    limit = max(1, min(int(limit), 100))
    roots = roots[:limit]
    visited = {row["symbol_id"] for row in roots}
    queue = deque((row, 0) for row in roots)
    edges = set()
    result = []
    directions = ("upstream", "downstream") if direction == "both" else (direction,)
    while queue and len(result) < limit:
        root, level = queue.popleft()
        if level >= depth:
            continue
        for way in directions:
            for row in neighbors(conn, root, way, limit):
                if way == "upstream":
                    source, target = row, root
                else:
                    source, target = root, row
                key = (source["symbol_id"], target["symbol_id"])
                if key in edges:
                    continue
                edges.add(key)
                result.append({
                    **row, "direction": way, "depth": level + 1,
                    "source": source["qualified_name"], "source_path": source["path"],
                    "target": target["qualified_name"], "target_path": target["path"],
                    "confidence": "inferred",
                })
                if row["symbol_id"] not in visited and len(visited) < limit:
                    visited.add(row["symbol_id"])
                    queue.append((row, level + 1))
                if len(result) >= limit:
                    return result
    return result
