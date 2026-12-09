"""Bounded, deterministic knowledge-graph views of the existing repository index.

Inspired by Graphify (https://github.com/Graphify-Labs/graphify).
No upstream source copied; no additional index, parser, network or model calls.
File-level name-resolution edges are inferred, not proven call targets.
"""
from collections import deque
from pathlib import PurePosixPath

ACTIONS = ("stats", "query", "neighbors", "affected", "path", "hubs", "communities", "symbol")
MAX_FILES = 2000
MAX_EDGES = 10000
MAX_SYMBOLS = 10000


def validate_args(args):
    if not isinstance(args, dict) or set(args) - {"action", "query", "source", "target", "limit", "hops"}:
        raise ValueError("Invalid graph arguments")
    action = args.get("action", "stats")
    if action not in ACTIONS:
        raise ValueError("Unknown graph action")
    for key in ("query", "source", "target"):
        if key in args and (not isinstance(args[key], str) or len(args[key]) > 512):
            raise ValueError("Graph search text must be at most 512 characters")
    for key in ("limit", "hops"):
        if key in args and (type(args[key]) is not int or not 1 <= args[key] <= (40 if key == "limit" else 8)):
            raise ValueError("Invalid graph traversal bounds")
    if action in ("query", "neighbors", "affected", "symbol") and not args.get("query", "").strip():
        raise ValueError("Graph query is required")
    if action == "path" and (not args.get("source", "").strip() or not args.get("target", "").strip()):
        raise ValueError("Graph path requires source and target")
    return action


def visible_path(path):
    p = PurePosixPath(path)
    return bool(p.parts) and not p.is_absolute() and all(
        part != ".." and not part.startswith(".") for part in p.parts)


def query_symbol(index, args, *, visible_only=True):
    """Exact symbol lookup and lexical references without a whole-graph snapshot."""
    query = args["query"].strip()
    limit = args.get("limit", 20)
    source = args.get("source", "").strip()
    # Filter hidden paths in SQL before applying the result limit, then validate
    # the returned paths as defense in depth.
    visible = " AND f.path NOT LIKE '.%' AND f.path NOT LIKE '%/.%' AND f.path NOT LIKE '/%'" if visible_only else ""
    with index._lock:
        db = index._conn
        meta = index.ready_stats()
        params = [query, query]
        path_filter = ""
        if source:
            path_filter = " AND f.path=?"
            params.append(source)
        definitions = db.execute(
            "SELECT f.file_id,f.path,s.name,s.qualified_name,s.kind,s.start_line,s.end_line "
            "FROM symbols s JOIN files f ON f.file_id=s.file_id "
            "WHERE (s.name=? OR s.qualified_name=?)" + path_filter + visible +
            " ORDER BY f.path,s.start_line,s.qualified_name LIMIT ?", (*params, limit + 1),
        ).fetchall()
        candidates = [dict(row) for row in definitions[:limit]
                      if not visible_only or visible_path(row["path"])]
        result = {"action": "symbol", "query": query, "index_generation": meta["generation"],
                  "index_state": meta["state"], "partial": meta["state"] != "READY" or len(definitions) > limit,
                  "definitions": [{k: v for k, v in row.items() if k != "file_id"} for row in candidates],
                  "confidence_note": "References are lexical name matches, not proven call targets."}
        if len(definitions) != 1 or len(candidates) != 1:
            result["status"] = "missing_or_ambiguous"
            return result
        selected = candidates[0]
        qualified = selected["qualified_name"] or selected["name"]
        incoming = db.execute(
            "SELECT f.path,r.target_name,r.kind,r.line FROM refs r JOIN files f ON f.file_id=r.file_id "
            "WHERE (r.target_name=? OR r.target_name=?)" + visible +
            " ORDER BY f.path,r.line,r.kind LIMIT ?", (qualified, selected["name"], limit + 1),
        ).fetchall()
        outgoing = db.execute(
            "SELECT f.path,r.target_name,r.kind,r.line FROM refs r JOIN files f ON f.file_id=r.file_id "
            "WHERE r.file_id=? AND r.line BETWEEN ? AND ?" + visible +
            " ORDER BY r.line,r.target_name,r.kind LIMIT ?",
            (selected["file_id"], selected["start_line"], selected["end_line"], limit + 1),
        ).fetchall()
        def references(rows):
            return [{**dict(row), "confidence": "INFERRED"} for row in rows[:limit]
                    if not visible_only or visible_path(row["path"])]
        result.update(status="found", incoming_references=references(incoming),
                      references_in_symbol_range=references(outgoing),
                      partial=result["partial"] or len(incoming) > limit or len(outgoing) > limit)
        return result


def query_graph(index, args, *, visible_only=True):
    action = validate_args(args)
    if action == "symbol":
        return query_symbol(index, args, visible_only=visible_only)
    limit = args.get("limit", 20)
    hops = args.get("hops", 2)
    # Read one coherent snapshot under the index's existing lock.
    # Snapshot limits are reported, never silently described as complete.
    with index._lock:
        db = index._conn
        meta = index.ready_stats()
        files = db.execute("SELECT file_id,path,language FROM files ORDER BY path LIMIT ?", (MAX_FILES+1,)).fetchall()
        rows = db.execute(
            "SELECT e.source_file_id,e.target_file_id,e.kind,e.weight FROM edges e "
            "ORDER BY e.source_file_id,e.target_file_id,e.kind LIMIT ?", (MAX_EDGES+1,)).fetchall()
        symbols = db.execute(
            "SELECT file_id,name,qualified_name,kind,start_line FROM symbols "
            "ORDER BY file_id,start_line LIMIT ?", (MAX_SYMBOLS+1,)).fetchall()
        nodes = {r["file_id"]: {"path":r["path"], "language":r["language"]}
                 for r in files[:MAX_FILES] if not visible_only or visible_path(r["path"])}
        names = {node: [] for node in nodes}
        for s in symbols[:MAX_SYMBOLS]:
            if s["file_id"] in nodes:
                names[s["file_id"]].append({"name":s["name"],"qualified_name":s["qualified_name"],
                                           "kind":s["kind"],"line":s["start_line"]})
        adj = {node:set() for node in nodes}
        rev = {node:set() for node in nodes}
        edges = []
        for row in rows[:MAX_EDGES]:
            a,b = row["source_file_id"],row["target_file_id"]
            if a in nodes and b in nodes:
                adj[a].add(b)
                rev[b].add(a)
                edges.append((a,b,row["kind"]))
        partial = (len(files)>MAX_FILES or len(rows)>MAX_EDGES or len(symbols)>MAX_SYMBOLS
                   or meta.get("state") != "READY")
        out = {"action":action, "index_generation":meta["generation"],
               "index_state":meta["state"], "freshness":meta.get("freshness",""),
               "partial":partial, "scope":"indexed visible files" if visible_only else "indexed workspace files",
               "confidence_note":"INFERRED: cross-file reference resolved by name; verify source before editing."}
        def sortkey(n):
            return nodes[n]["path"]
        def seeds(text):
            q = text.strip().casefold()
            exact = [n for n in nodes if nodes[n]["path"].casefold() == q]
            if exact:
                return sorted(exact,key=sortkey)
            exact = [n for n in nodes if any(q in (str(s["name"]).casefold(),str(s["qualified_name"]).casefold()) for s in names[n])]
            if exact:
                return sorted(exact,key=sortkey)
            # Token match provides deterministic lexical search, not semantic inference.
            terms = q.replace("/"," ").replace("."," ").split()[:8]
            scores = []
            for n in nodes:
                label = (nodes[n]["path"]+" "+" ".join(str(s["name"]) for s in names[n])).casefold()
                score = sum(t in label for t in terms if len(t)>1)
                if score:
                    scores.append((-score,sortkey(n),n))
            return [n for _,_,n in sorted(scores)]
        def expand(start, reverse=False, both=False):
            seen = dict.fromkeys(start[:limit],0)
            queue = deque(seen)
            while queue and len(seen)<limit:
                n=queue.popleft()
                if seen[n]>=hops:
                    continue
                neighbors = (adj[n]|rev[n]) if both else rev[n] if reverse else adj[n]
                for dst in sorted(neighbors,key=sortkey):
                    if dst not in seen:
                        seen[dst]=seen[n]+1
                        queue.append(dst)
                        if len(seen)>=limit:
                            break
            return seen
        def node(n):
            return {**nodes[n],"symbols":names[n][:6],"symbol_count":len(names[n]),
                    "incoming":len(rev[n]),"outgoing":len(adj[n])}
        def edge(a,b,kind):
            evidence = db.execute(
                "SELECT r.target_name,r.line FROM refs r JOIN symbols s ON "
                "(s.name=r.target_name OR s.qualified_name=r.target_name) "
                "WHERE r.file_id=? AND s.file_id=? AND r.kind=? "
                "ORDER BY r.line,r.target_name LIMIT 1",(a,b,kind)).fetchone()
            return {"source":sortkey(a),"target":sortkey(b),"kind":kind,"confidence":"INFERRED",
                    "evidence":dict(evidence) if evidence else None}
        if action=="stats":
            out.update(files=len(nodes),edges=len(edges),symbols=sum(map(len,names.values())))
            return out
        if action=="hubs":
            selected=sorted(nodes,key=lambda n:(-len(adj[n]|rev[n]),sortkey(n)))[:limit]
        elif action=="communities":
            remaining=set(nodes)
            groups=[]
            for start in sorted(nodes,key=sortkey):
                if start not in remaining:
                    continue
                remaining.remove(start)
                group=[start]
                # Weak connected components, not Leiden clustering.
                queue=deque([start])
                while queue:
                    n=queue.popleft()
                    for dst in sorted(adj[n]|rev[n],key=sortkey):
                        if dst in remaining:
                            remaining.remove(dst)
                            group.append(dst)
                            queue.append(dst)
                groups.append(group)
            groups.sort(key=lambda g:(-len(g),sortkey(g[0])))
            out["algorithm"]="weak_connected_components"
            out["community_count"]=len(groups)
            out["communities"]=[{"size":len(g),"files":[sortkey(n) for n in sorted(g,key=sortkey)[:limit]]} for g in groups[:min(limit,10)]]
            return out
        elif action=="path":
            starts,targets=seeds(args["source"]),seeds(args["target"])
            if len(starts)!=1 or len(targets)!=1:
                out["status"]="missing_or_ambiguous"
                out["source_candidates"]=[sortkey(n) for n in starts[:limit]]
                out["target_candidates"]=[sortkey(n) for n in targets[:limit]]
                return out
            start,target=starts[0],targets[0]
            parents={start:None}
            distance={start:0}
            queue=deque([start])
            while queue and target not in parents:
                n=queue.popleft()
                if distance[n]>=hops:
                    continue
                for dst in sorted(adj[n],key=sortkey):
                    if dst not in parents:
                        parents[dst]=n
                        distance[dst]=distance[n]+1
                        queue.append(dst)
            if target not in parents:
                out["status"]="not_found_within_bounds"
                return out
            path=[target]
            while parents[path[-1]] is not None:
                path.append(parents[path[-1]])
            selected=list(reversed(path))
            pairs=set(zip(selected,selected[1:]))
            out["path"]=[sortkey(n) for n in selected]
            out["edges"]=[edge(a,b,k) for a,b,k in edges if (a,b) in pairs][:80]
            out["nodes"]=[node(n) for n in selected]
            return out
        else:
            roots=seeds(args["query"])
            out["seed_candidates"]=[sortkey(n) for n in roots[:limit]]
            seen=expand(roots,reverse=action=="affected",both=action in ("neighbors","query"))
            selected=list(seen)
            out["distances"]={sortkey(n):d for n,d in seen.items()}
            out["bounded"]=len(selected)>=limit or len(roots)>limit
        chosen=set(selected)
        out["nodes"]=[node(n) for n in selected]
        out["edges"]=[edge(a,b,k) for a,b,k in edges if a in chosen and b in chosen][:80]
        return out
