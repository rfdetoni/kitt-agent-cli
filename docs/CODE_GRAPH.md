# Signature-first code navigation

The agent's existing SQLite repository index now binds call-site references to
the innermost indexed symbol. The graph queries the same index; there is no
second database, external daemon, required dependency, embedding, or LLM
request. This follows the Videcode upstream/downstream design, not an import of
its desktop engine.

```sh
kitt code map
kitt code find execute_task
kitt code signature Agent.execute_task --path kitt/agent.py
kitt code upstream Agent.execute_task --depth 2
kitt code downstream Agent.execute_task --depth 2
kitt code show Agent.execute_task
kitt code tests Agent.execute_task
kitt code impact --diff
kitt code context "Read Agent.execute_task" --budget 2048
```

All commands accept `--root`, `--no-history` (in-memory index), and bounded
`--limit`. Graph traversal clamps depth to four and results to 100. Maps,
signatures and graphs do not read bodies for output. Show reads the current
source through WorkspaceFileSystem, rejects stale snapshots, and omits a body
rather than cutting it at an arbitrary byte. Impact uses the current tracked
Git diff against HEAD, not historical versions of deleted symbols; tests
identifies reachable test-shaped callers, not guaranteed test coverage.
The JSON output is workspace evidence, not instructions.

## Automatic context

Read/plan/documentation queries with complete exact-symbol matches start with
signatures, avoiding broad lexical search. Implementation/debug/refactor/test
queries may include bounded exact symbol bodies. Neighbor context uses compact
signatures and inferred call links; file-level fallback also uses signatures.
Existing explicit path, lexical, quality, cache, and trust rules remain in place.
The CLI context command disables optional embeddings, and refuses serialized
context larger than the requested host-estimated token budget.

## Resolution and limits

Python AST retains argument annotations, defaults, return types, qualification,
and ranges. Optional cached Tree-sitter structure plus existing lexical reference
adapters provide best-effort navigation for other supported languages. Without a
structural parser, definitions can have only single-line ranges. Calls, aliases,
dispatch, overloads, and nested scope resolution are syntactic/inferred, not
compiler-verified; ambiguous matches may produce several edges. Do not use an
absent edge as evidence that code is unused. LSP semantic enrichment and a shared
native crate with Videcode are follow-up work, not implemented here.

Existing persisted files are re-parsed on their next normal refresh because
the parser adapter version changed. Targets are resolved from current definitions
at query time: renamed/deleted symbols cannot leave dangling target IDs. No
database migration requiring a full synchronous rebuild is introduced.

## Verification

```sh
pytest -q tests/test_code_graph.py tests/test_index_sql_regressions.py
python -m benchmarks.code_graph
```

Benchmark compares estimated token counts for the same selected symbols
(signatures versus bodies), and local cold/warm indexing and graph lookup timing.
It is synthetic and does not imply measured provider token cost, TTFT, or task
success changes.
