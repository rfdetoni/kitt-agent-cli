# Signature-first code navigation

The agent's existing SQLite repository index now binds call-site references to
the innermost indexed symbol. The graph queries the same index; there is no
second database, external daemon, required dependency, embedding, or LLM
request. This follows the Videcode upstream/downstream design, not an import of
its desktop engine.

## Automatic context

No public commands or tool definitions are required. A natural-language task
such as "Corrija o timeout de conexão" enters the existing turn context builder.
The host reuses the structured task intent, discovers likely symbol names from
the repository index, expands call dependencies and selects bounded source
evidence before the model request. Explicit symbols take precedence; inferred
matches do not disable lexical fallback. For implementation tasks it expands a
small number of target bodies under a shared budget, keeping graph neighbors as
signatures. The final serialized evidence is measured and trimmed locally; it
does not require a separate model request to summarize.

File writes through the host already update the shared index. Arbitrary
executed shell commands that cannot be classified read-only invalidate the
context cache and coalesce a bounded metadata reconciliation at the next
context retrieval, including failed commands which may have written files.
During a running turn the model must verify current source ranges before editing;
the original context pack is not silently rewritten after execution starts.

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
