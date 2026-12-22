# Test impact and causal diagnostics

Cheap post-edit verification can use the shared repository index to add
Python tests that transitively depend on changed source files, not only tests
with matching filenames. The verifier walks reverse file references (three
hops, 96 files, at most 24 additional tests) and invokes the existing
`python.targeted-tests` check with exact file arguments. The host checks
authorization and charges the validation operation before starting it in the
existing isolated runner.

This is fast **triage**, not test-coverage proof. Index edges are inferred by
symbol name; dynamic imports, aliases, plugins and shared fixtures can escape
static inference. A partial index, capped traversal, unsupported language or
Python configuration edit falls back to existing checks. The full suite and
registered project gates are unchanged; focused success never counts as
workspace-wide verification. Without pytest, the existing unittest path
remains available. No LLM or separate repository scan is used.

For a diagnostic with a local coordinate, KITT can include five source lines,
the containing symbol's indexed range and a short inferred caller/callee chain.
Source is admitted only by the principal's existing read capability, path
scope and file policy. It is bounded, redacted, and rejected if its digest no
longer matches the indexed file. Edges are navigation hints, not proof of root
cause. No source read or extra prompt tooling is required for simple errors.

Reproduce with `pytest -q -s tests/test_impact_and_causal_diagnostics.py`.
The synthetic 42-source-file fixture collected one relevant test in the
focused phase instead of forty (97.5% fewer), then ran all forty in the final
phase. This measures test selection, not a production latency or coverage claim.
