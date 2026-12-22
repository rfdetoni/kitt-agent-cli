# Incremental repository context

The Agent uses one repository index for file retrieval, FTS and the inferred
code graph. Whole-workspace discovery is not a whole-workspace content read.
Reconciliation now uses one Git inventory, reuses the no-follow file stat
returned by the scanner and skips the binary prefix probe for recognized
unchanged files. Identity, mtime, size and the filesystem change stamp are cheap
cache hints, not content proofs. For changed files and explicit dirty paths,
the index reads and hashes the exact bytes. A metadata-only touch never
triggers parsing or a new context generation. Old indexes add the change stamp
column additively and verify old rows on the next reconciliation.

File reads and parsing do not hold the SQLite reader lock. Parsed file changes
are written in short batches; a concurrent refresh cannot overwrite a more
recent indexed row with an older parse. Unstable reads are marked partial and
the affected paths are retried; a transient read error does not delete an
existing index row. A failed full reconciliation rebuilds its unfinished edge
updates on recovery. A bounded scan never marks a partial inventory complete. Permission and
no-symlink policy stay in the workspace filesystem. These metadata checks do
not replace the exact byte preconditions required before editing user files.

File-level graph edges are rebuilt only for changed reference sets or callers
affected by added, removed or renamed definition names. A body-only edit
still updates its chunks and symbol lines, without reranking the file graph.
SQL deduplicates the edge join and constrains the refresh to affected source
batches. Symbol-level references remain inferred, not a compiler-resolved
call graph. An unchanged file can retain its previous module grouping when
only a nested manifest is added or removed; module membership is not a
build-system dependency graph.

The same ordinary build/test handlers extract compact, untrusted compiler
navigation hints without a model call. Rust error/location pairs and Python
tracebacks retain source navigation, while outside paths and credential-like
messages are excluded or redacted. This is not a command or proof of success:
the exit status and retained raw log are independent.

## Synthetic benchmark

Run from a checkout with dependencies installed:

```sh
PYTHONPATH=. python benchmarks/repository_incremental.py --files 4000 --repeats 7
```

The script creates its own disposable Git workspace, validates expected
update counts and graph fan-in at both revisions, and prints timings and operation
counts. Example from a single cloud host, Python 3.14, 4,002 files:

| Scenario | Before p50 | After p50 | Work difference |
|---|---:|---:|---|
| Unchanged reconciliation | 248.4 ms | 151.7 ms | Prefix reads 4,002 → 0 |
| Reconcile one body-only edit | 404.1 ms | 124.3 ms | Full graph rebuilds 1 → 0 |
| Refresh a batch of 64 body-only edits | 128.6 ms | 86.0 ms | Edge refreshes 1 → 0 |

These are timings on a synthetic graph, not observed model latency or a promise
about a different filesystem or repository. The cold-start row is one sample,
not a matched statistical comparison. Reproduce before/after with identical
fixtures and environment, invoking the same script with `PYTHONPATH` pointed at
each checkout.
