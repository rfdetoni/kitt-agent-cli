# Token Optimizer techniques in KITT

Reviewed [alexgreensh/token-optimizer](https://github.com/alexgreensh/token-optimizer)
at `50e19d9b416e6b196746a1ff19a38d3154ff328e` (5.13.87). Its published license is
PolyForm Noncommercial 1.0.0. KITT uses independent implementations of general
techniques; no upstream source or dependency was incorporated.

| Technique | KITT decision |
|---|---|
| Repeated-fetch guard | Factor identical consumed output after execution. Every read still runs, and every result gets its own durable artifact. Changed output stays distinct. |
| Built-in tool output compression | Use reversible row tables for supported search/list shapes only when the complete model representation, including recovery, is materially smaller. |
| Deferred instructions | Reuse metadata-only skills, bounded `skill.call` paging and live capability discovery already implemented in Lean v2. |
| Session checkpoints | Reuse the model-input ledger, artifact receipts and background atomic condensation. |
| Cache-aware organization | Reuse byte-stable system/tools and opt-in local prompt-cache routing. Server usage alone does not prove KV reuse. |
| Model routing | Reuse KITT's existing local provider profiles and task router. Upstream model names and pricing are not a portable local-model policy. |
| Billing/session structural deduplication | Useful for accounting analysis; it does not by itself reduce the model request. No second accounting store added. |
| Global hooks, configuration rewriting, keepwarm daemons | Outside KITT's bounded runtime pipeline; no global configuration change or background keepwarm service added. |

## Consumed evidence

`application/evict_payloads.py` uses host-registered message objects. A typed user
message cannot mark itself as host evidence by copying an output header or receipt.
The application persists the redacted original before replacing it. Missing or
failed storage keeps the original message. A replacement must save at least 10%
according to the existing `TokenCounter`, including its recovery locator.

An exact digest and preview identify repeated consumed results within the current
turn. Later receipts factor the preview, retain their own artifact, and reference
the previous equivalent receipt. This does not cache tool execution or infer that
the same arguments will produce the same result. The index is local to the
compaction call; there is no shared cache, TTL or new database.

`benchmarks/context_receipts.py` models ten fresh, equal reads. Each full new
result reaches the simulated model before it becomes eligible for eviction.
The artifact test double retains all ten outputs; separate integration tests
verify recovery through the real workspace/conversation-scoped ArtifactStore.

| Host-estimated tool-result context metric | Before (`f1dd29f`) | After |
|---|---:|---:|
| Cumulative input across ten reads | 17,395 | 14,902 (−14.3%) |
| Final retained context | 1,330 | 703 (−47.1%) |
| Recoverable full results | 10 | 10 |

These are deterministic repeated-output fixtures, not a claim about all sessions
or actual provider tokenization. The independent multi-file benchmark remains
the integration guard. CI checks both workloads.

The multi-file integration workload changes 23,554 → 23,356 estimated input
tokens (−0.8% additional; −79.6% from the 114,250-token P0 baseline). Repeated
outputs are a distinct workload; their larger savings must not be generalized
to sessions that mostly return unique evidence.

## Search and list projections

Supported detailed search/list results use tagged JSON tables with explicit
columns, ordered rows and every original diagnostic field in `meta`. Search
paths occur once in an indexed path array. Decoding restores every row value,
including match text and surrounding lines. Unknown row shapes stay unchanged.
The original redacted JSON is persisted first; the model output includes a
scoped `artifacts.hydrate` locator and paging instructions. Storage failure or
less than 10% savings preserves the original output.

`benchmarks/tool_views.json` measures synthetic bounded fixtures with the real
ArtifactStore. The comparison includes the actual recovery locator:

| Fixture | Full result tokens | Projected tokens | Reduction |
|---|---:|---:|---:|
| Detailed search: 12 hits / 4 paths | 718 | 552 | 23.1% |
| List: 20 entries | 365 | 292 | 20.0% |
| List: one entry | 20 | 20 | No projection |
| Search: default files view | 718 | 240 | 66.6% versus full matches |

The last row compares full matches with a progressive summary; it is **not** an
incremental win over the previous default summary. That old summary already
discarded match context, could lose diagnostics without archival, and could
overstate savings. It now retains diagnostics and a recoverable original, and
reports only the measured serialization difference. Small results may remain
detailed when a safe summary costs more. These fixture gains are not added to
the multi-file benchmark percentage.

Integrated validation: **1,137 passed, 8 skipped, 142 subtests**; cleanroom,
compileall, critical Ruff and both benchmark gates passed. The final multi-file
measurement is **23,356 estimated tokens**, stable system/tools across turns,
279 system tokens and **93.03 ms / 10 KITT modules** for fresh-process help.

## Evidence and security review

| Severity | Confidence | Location | Problem / impact | Secure fix | Validation |
|---|---|---|---|---|---|
| Medium | High | `application/evict_payloads.py` | A receipt could replace a result without durable storage; output text could masquerade as an artifact locator. | Persist redacted originals and use only the returned scoped artifact ID. | Storage-failure, forged-locator and real recovery tests. |
| Medium | High | `core/turn_tool_loop.py` | Text headers alone could classify user input as host output. | Pass the actual host message objects to assistant/result eviction. | User-imitation and forged-receipt tests. |
| Medium | High | `runtime/progressive.py` | The default summary could discard match context/diagnostics without recovery and overstate saved tokens. | Archive first, preserve diagnostics, compare exact emitted serialization and keep raw output on failure. | Actual scoped hydration, cross-conversation denial, failed-store, no-gain and handler-serialization tests. |

Workspace containment, approvals, child capabilities, sandboxing and egress
checks remain in the existing execution path. Artifact writes use the existing
store and its transaction/resource ownership. No read is skipped and no receipt
is executable. Provider request bytes and token estimates remain observable in
the existing model-input ledger.
