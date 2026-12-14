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

## Evidence and security review

| Severity | Confidence | Location | Problem / impact | Secure fix | Validation |
|---|---|---|---|---|---|
| Medium | High | `application/evict_payloads.py` | A receipt could replace a result without durable storage; output text could masquerade as an artifact locator. | Persist redacted originals and use only the returned scoped artifact ID. | Storage-failure, forged-locator and real recovery tests. |
| Medium | High | `core/turn_tool_loop.py` | Text headers alone could classify user input as host output. | Pass the actual host message objects to assistant/result eviction. | User-imitation and forged-receipt tests. |

Workspace containment, approvals, child capabilities, sandboxing and egress
checks remain in the existing execution path. Artifact writes use the existing
store and its transaction/resource ownership. No read is skipped and no receipt
is executable. Provider request bytes and token estimates remain observable in
the existing model-input ledger.
