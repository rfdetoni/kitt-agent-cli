# Performance and benchmark methodology

## Runtime composition and optional dreaming

The composition root now lives at `kitt/composition/runtime.py`; the old module
was removed. Dreaming is constructed on an explicit `/dream` request, using the
existing egress policy. `/dream --help` constructs nothing. Initialization and
shutdown share the lifecycle lock. Failed construction closes the provider
client; successful construction registers it for shutdown.

Five fresh processes per revision, using runtime source immediately before and
after this change, produced these medians. Filesystem caches were uncontrolled;
the small timing difference does not prove a reliable latency improvement.
Raw samples: `benchmarks/runtime_lazy_dreaming.json`.

| Measurement | Before | After |
|---|---:|---:|
| Runtime import | 358.91 ms | 352.18 ms |
| Runtime build, ephemeral persistence | 43.53 ms | 43.58 ms |
| KITT modules after build | 349 | 339 |
| Dreaming modules after build | 10 | 0 |
| Dreaming provider clients created on build | 1 | 0 |

Validation: 21 lifecycle/resilience/architecture tests passed, covering concurrent
initialization, disabled mode, failure cleanup, and a fresh process asserting
that building a runtime imports no dreaming modules. The composition relocation
separately passed 45 tests and two subtests.

Security review: **Medium severity, high confidence**. The previous composition
built a dreaming provider client without registering it for runtime shutdown
(`kitt/composition/runtime.py`), retaining unused transport resources. Lazy setup
now closes it on failure and shutdown; lifecycle tests validate both paths.
Approval, path, sandbox, capability, and egress boundaries are unchanged.

Extensions are now constructed at `runtime.start()`, where their existing
transactional start/stop lifecycle is explicitly requested. A shared lifecycle
lock prevents duplicate extension and specialist registries. Building or closing
an unused runtime does not construct them. The Ghidra completion receipt validator
is host verification, shared by goals and explicit RE commands; its implementation
now lives in `kitt/validation`, so importing a goal checker loads no plugin.

Five fresh processes per revision, with imports pinned to this worktree, measured
build medians of **43.59 → 30.25 ms** and KITT module counts of **337 → 311**.
Extension modules after build fell **23 → 0**. Runtime import medians were
355.17 → 349.88 ms; filesystem caches were uncontrolled. Raw samples are in
`benchmarks/runtime_lazy_extensions.json`. Forty focused tests passed, including
concurrent initialization, Ghidra receipt validation and module smoke checks.

The old `kitt.core.runtime` import is an intentional contract break. External
namespace packages, including an installed assistant runtime, must import
`kitt.composition.runtime`; no compatibility module was added. Agent CLI smoke
tests exercise the modules owned by this distribution.

Application/domain separation remains incomplete.

## Turn resource ownership

Standalone turn composition retains its ExitStack for shutdown, including its
registry, engine and index. Injected resources remain with their caller. Registry
shutdown closes an engine only when it created that engine; the runtime closes
its own shared engine after consumers stop. Processor disposal is serialized and
idempotent. Resource cleanup failures propagate instead of disappearing.

| Severity | Confidence | Location | Problem | Impact | Secure fix | Validation |
| --- | --- | --- | --- | --- | --- | --- |
| Medium | High | `kitt/core/turn_processor.py`, `kitt/tools/registry_core.py`, `kitt/composition/turn.py` | Consumers closed borrowed context engines and successful assembly discarded ownership | Another consumer could lose its shared index; process resources could remain open | Retain composition-owned cleanup callbacks and close only owned engines; runtime owns shared-engine disposal | Successful/failed assembly, borrowed-index preservation, concurrent idempotent disposal; 31 focused tests passed |

The full suite after this slice passed 1,168 tests and 142 subtests, with the same
eight environment-dependent skips. Those skips are not live integration proof.
No permissions, path containment, capabilities or process sandbox were relaxed.

## Lean P5: executable regression gates

`python benchmarks/token_regression.py --check --output benchmarks/token_p5_lean.json`
replays the original ten-call, nine-tool workload writing 43,000 bytes to five
files, then makes an additional follow-up turn in the same session. Follow-up
tokens are excluded from the original workload total and its prefix is checked
against all ten original requests. The added turn decodes one prior event.

| Metric | P0 baseline | P5 |
| --- | ---: | ---: |
| Estimated input tokens | 114,250 | 23,554 (−79.4%) |
| First / tenth request tokens | 3,113 / 15,229 | 1,078 / 3,676 |
| Fixed system prompt tokens | not separately recorded | 279 |
| Help startup median | 517.54 ms | 101.59 ms |
| KITT modules imported by help | 331 | 9 |
| Prefix hashes in original + follow-up turns | variable | one |

CI rejects workload drift, input above 30% of baseline, a changing system/tools
prefix, a fixed system prompt above 800 estimated tokens, help median at or above
300 ms, or 60 or more KITT imports. Replay and CLI import tests run alongside
the complete suite. CI saves the measurement JSON as a workflow artifact.

P5 validation: **1,104 passed, eight skipped, 142 subtests passed** in 30.70 seconds.
Cleanroom, compileall and critical Ruff checks passed. Golden replay is included
in the full suite; the benchmark gate passed with the measurements above.

The prefix check covers the same loadout across two real TurnProcessor turns;
schema-only tests additionally cover differing planned tool sets. Token counts
are host estimates. Replay preserves canonical redacted host request bytes,
segment order and native definitions, not exact HTTP serialization. Startup uses
fresh processes with uncontrolled filesystem caches; the module budget counts
KITT modules, not Python's standard library. Actual local prompt evaluation and
KV-cache reuse have not been measured.

### Security and data-integrity review

| Severity | Confidence | Location | Problem / impact | Fix | Validation |
| --- | --- | --- | --- | --- | --- |
| Medium | High | `kitt/runtime/safe_runtime.py::_dispatch` | Policy aliases exposed incorrect argument contracts for direct handlers | Reuse only verified delegate metadata; explicitly mark missing contracts unavailable | Wrong-alias, missing-registry and unavailable-contract tests |
| Medium | High | `kitt/runtime/safe_runtime.py::_dispatch` | Missing `args` in artifacts.store metadata raised KeyError during discovery | Read optional metadata safely and return explicit unavailable status | Artifact-discovery regression |
| Medium | High | `kitt/runtime/safe_runtime.py::_dispatch` | `authorized` implied that capability presence granted permission | Rename to `capability_permitted` and state that execution still checks host policy | Denied write leaves workspace untouched |

Discovery still accepts at most eight registered names, and its eight-delegate
response is tested below 32,000 bytes. These changes grant no authority and do
not change execution, approvals, sandbox or containment. Documentation cleanup
removes 104 historical release notes; Git and CHANGELOG preserve their history.
`docs/REPOSITORY_PRUNING.md` lists merged refs for operator review only.

Remaining mission scope: complete physical/dependency separation into
domain/application/adapters/interface/composition; lazy optional services during
full runtime composition; full direct-handler argument disclosure and the
requested explicit lean operation loadout; live local KV measurements. The
current performance results do not establish completion of those requirements.

## Lean P4: on-demand skills and offline learning

The same 600-line skill fixture injected 4,000 characters / 1,025 estimated
tokens through the previous loader; metadata-only disclosure emits 70 characters /
17 tokens (98.3% less). Bodies are paged through `skill.call` with `mode=read`;
binary/env/config requirements and trust are checked before disclosure. Scoped
guidelines are eligible only for matching target globs, including mandatory rules.

`benchmarks/token_p4_lean.json` retains the original ten-call, nine-tool, 43,000-byte
workload: 23,554 estimated input tokens versus 114,250 baseline (79.4% less).
CLI help median is 102.35 ms with nine KITT modules. These are host estimates and
fresh processes; they do not measure actual provider KV-cache reuse.

`kitt learn probe manifest.json --profile NAME` runs exactly two tool-free local
completions, with zero recursion and no provider retries. The JSON manifest has
`name`, `task`, `expected`, `candidate` and `recursion_budget: 0`. An existing
workspace harness skill is replaced only when both outputs exactly match the
expected answer and the candidate uses fewer estimated input tokens. Responses
are redacted artifacts; the intervention ledger records the comparison. The
returned refinement ID supports `kitt learn undo ID` using existing revision
history. This validates one supplied task, not general coding quality; it is not
a worktree execution experiment. No local model server was available for a live
probe in this run. Existing child results already use `CHILD_RESULT` artifacts;
parent observation returns artifact references and bounded summaries.

P4 gate: 1,099 tests passed, eight skipped, 142 subtests passed in 30.62 seconds;
clean-room source guard passed. Security review found no unresolved concrete
finding in these changes: missing prerequisites fail closed, scoped dependencies
cannot reintroduce ineligible guidelines, probe files use workspace containment,
and applying/undoing learned revisions uses existing transactional scope checks.

Performance claims in KITT must be reproducible and scoped to the measured layer.

## Existing benchmarks

Run from the repository root:

```bash
python benchmarks/native_engine_bench.py /path/to/repo --query Service --rounds 8
python benchmarks/scale_benchmark.py --files 1000
python benchmarks/safe_runtime_benchmark.py
python scripts/benchmark_tui.py
python scripts/benchmark_context_budget.py
```

## Python vs native comparison

`benchmarks/native_engine_bench.py` reports the selected backend through `engine.status`. Compare the same repository, query, machine and round count twice:

1. with the optional `kitt_native` wheel unavailable/disabled so the portable Python path is selected;
2. with the validated `kitt_native` wheel installed so native acceleration is selected.

Record:

- backend identity/status;
- mean latency;
- p95 latency;
- result count;
- repository size;
- CPU/model/machine;
- Python version;
- native/toolbox revision.

Do not compare different repositories or queries and call the result a backend speedup.

## Benchmark levels

**Microbenchmark:** one deterministic operation, useful for regression detection.

**Component benchmark:** repository indexing/search/runtime behavior under a controlled workload.

**End-to-end Agent benchmark:** user objective through provider/tool loop and validation. This includes provider/network/model variance and must not be presented as native-engine performance alone.

## Resource measurements

Latency is always collected. CPU and resident memory should be collected by the external OS/process harness when a performance investigation needs them; the benchmark scripts intentionally avoid adding a runtime dependency solely for metrics.

## Reporting

When documenting a performance change, include the command, revisions, machine description, input size and repeated-run statistics. Prefer p50/p95/p99 or mean+p95 over one-shot timings.

No benchmark result is a compatibility contract. Correctness, bounded resources and security gates take priority over throughput.

## Lean v2 — P0 baseline

Source: `930f933ab13f4a1f0fdd9b8df595d3b2075240b9` (remote main verified).
Command: `python benchmarks/token_regression.py --output benchmarks/token_baseline.json`.
Python 3.14.4, Linux, existing project virtual environment. No live model or network.
The mock replaces only the provider: real turn preparation, tool dispatch, workspace
mutations, approval policy, ledger and artifacts remain active in a temporary workspace.
Ten model rounds perform five writes (43,000 UTF-8 bytes) and four reads, then finish.
The benchmark explicitly grants a 12-call budget to keep this workload fixed when
the production default becomes eight. A failed tool or incomplete turn fails the run.

| Measurement | P0 |
| --- | ---: |
| Estimated total input tokens, including native schemas | 114,250 |
| Round 1 / round 10 estimated input | 3,113 / 15,229 |
| Request bytes, round 1 / round 10 | 12,739 / 61,509 |
| CLI help, fresh process median (3 runs, filesystem cache uncontrolled) | 517.54 ms |
| Imported KITT modules for help | 331 |
| Reconciliation events read in this small session | 1 |

These are **host token estimates**, not measured model usage. Within this turn the
system+schema hash is already stable. At baseline, cross-turn schema stability was an
expected-failure regression test because the enum depended on the turn's tool plan.
The small-session event count does not establish snapshot lookup complexity.
Real `prompt_eval_count` and cold-storage startup require separate hardware runs.

Golden replay now includes canonical redacted host-request bytes, native schemas,
and context segment order. This captures the host boundary, not provider-specific
HTTP framing. Existing ledger redaction remains authoritative; secrets are never
stored in a second raw request blob.

### P1.1 — completed mutation payloads

The identical P0 workload now estimates **40,786** input tokens versus
114,250 baseline (**64.3% less**). Round 10 falls from 15,229 to 4,777.
See `benchmarks/token_p1_eviction.json`. Completed mutation arguments are
stored as content-addressed artifacts before their historical call becomes a
non-executable receipt with operation, path, digest, head/tail preview and paged
hydration instruction. A failed artifact write retains the original call.
Structured arguments are redacted before serialization, avoiding escaped-newline
boundary bypasses; the ledger uses the same redactor. This does not measure KV
cache reuse or actual provider tokenization. P2 subsequently adds bounded overflow recovery.

Focused proof: 27 tests passed (receipts, secret boundaries, output evidence,
ledger replay and tool-loop decomposition). Security review: durable offload is
required before eviction; pending calls remain verbatim; receipt text cannot be
parsed as an executable tool frame. No policy, approval or sandbox path changed.

### P1.2–P1.5 — stable native contract and lean context

The same workload estimates **24,823** input tokens (**78.3% less** than P0);
round 1 is 1,217 and round 10 is 3,793. The model-visible runtime schema no longer
depends on the turn's planned operations, edit strategy or sandbox availability.
The native guidance is under 2KB and omits Python repr, repeated operation enums
and XML. `runtime.capabilities` lists the host catalog and discloses up to eight
registered underlying tool argument definitions on demand; operations implemented
directly by the runtime currently return no argument definition. Policy remains
the execution authority; disclosure never grants a capability.

Only the execution contract and tool guidance occupy the local system prompt;
session/turn evidence is labelled in user context, followed by the original user
request verbatim. Envelope labels are `[CTX:KIND]`; trust, recovery and digests
remain host metadata. The duplicate persona aliases and legacy prompt-rewriting
branch were removed. Cross-plan schema stability now passes without xfail.
Real local model KV reuse has not been measured. Full removal of the internal
legacy dispatch surface, and complete per-operation deferred argument schemas,
remain outstanding.

Provider normalization was also checked: native conversion no longer injects
the entire operation enum when the host intentionally leaves disclosure open.
The static schema accepts disclosed operation names; runtime authorization is
still enforced at dispatch.

### P2 — measured accounting and whole-message compaction

The P0 workload after P2 estimates **23,964** input tokens (P0: 114,250;
**79.0% less**). Rounds 1/10: 1,119/3,717. See
`benchmarks/token_p2_lean.json`. Fresh-process help median is **97.55 ms**,
with **9 KITT modules**; filesystem cache remains uncontrolled. This new-session
workload decodes zero prior events; the indexed lookup microbenchmark below is
the complexity proof. Mock usage is deliberately absent, so these numbers do
not claim a calibration or actual KV-cache speedup.

Real input usage now anchors the previous request plus estimated new messages.
A bounded factor is persisted under provider/endpoint/model identity and restored
through the indexed ledger query; conversations have independent measured anchors.
Changing an old message invalidates the anchor. Synthetic regression tests prove
exact accounting at the measured anchor and bounded rejection of invalid factors;
real model tokenizer accuracy still requires provider measurements.

History projection preserves the first two messages, latest typed user and live
pair, evicts complete units, and removes consumed leading thinking blocks.
Explicit local context overflow permits one projected retry; a second overflow or
oversized protected content fails closed. Required protocol JSON is never clipped.

Compaction first attempts deterministic reduction and commits only when at least
10% is removed. It retains first two/recent entries verbatim and a cumulative,
case-sensitive file set. Maintenance runs on one lazy worker with an eight-job
bound, explicit shutdown and the independent `summarize` route. The source tree
remains immutable. A SQLite transaction atomically updates the new view,
compaction record and `ContextCondensed` event; a changed active cursor discards
stale work. Projection observation follows commit. Active in-turn transcript
pressure is handled by deterministic eviction/projection; a completed tree summary
is consumed by subsequent history construction.

Reserve is 25% for local windows through 32k; larger windows reserve the greater
of 15% and 16k. Background work may begin at 80% of that threshold. Small explicit
model windows are preserved; unknown model windows fall back to a shared 32k.
Defaults are 8 model calls, 24 tool calls, $2, 2,000 harness characters and one
4,000-character skill. Memory/history budgets are 300/600 tokens. Obsolete
compaction trigger knobs and the V1 context-pack truncator were removed; JSONL
uses binary search over complete record prefixes. Envelope fitting prioritizes
code evidence before auxiliary instructions, independently of prefix placement.

Validation: **1,073 passed, 8 skipped, 142 subtests** in the full suite, followed by
3 new default/priority/JSONL checks passing. Cleanroom and compileall passed.
Security/data review: rollback and stale-cursor tests prove no partial view swap;
original evidence survives projection; pending tool calls and authorization,
approvals, workspace containment, sandbox and child-capability checks are unchanged.

### P3 — indexed snapshots, copy-on-write plans and lazy startup

On a 10,002-event session, the former 10,000-row scan decoded 10,000 records and
took **66.8204 ms**; indexed retrieval decoded one in **0.0135 ms**. The old scan
also returned the earlier snapshot because its first page omitted the latest.
For a 103,636-byte envelope, deepcopy took **0.1233 ms** versus **0.0090 ms** for
the copy-on-write projection, including host state; envelope deepcopies fell
from one to zero. These are component measurements on this host.

The scheduler uses one reusable execution worker, caller-supervised lease renewal,
event/deadline wakeups and jittered retries of at least five seconds. A 30-second
SQLite reconciliation fallback handles changes from other processes. Fencing is
checked before execution and before commit; shutdown/restart/lost-lease tests pass.
Help fell from 331 KITT modules/517.54 ms to nine/about 98 ms. Doctor dispatch
loads 45 KITT modules. Update checks run asynchronously behind an atomic one-hour
TTL cache. Provider call-contract and supported local cache-key work follows.

## P3 — CPU, startup and local prompt-cache routing

Same deterministic workload: 23,964 estimated input tokens (baseline 114,250,
−79.0%); the provider payload workload and ten model calls are unchanged.
`benchmarks/token_p3_lean.json` records help startup at 99.78 ms median, versus
517.54 ms baseline, and 9 KITT modules versus 331. These are fresh processes;
filesystem caches are uncontrolled. Doctor loads 45 KITT modules.

For 10,000 injected-client calls, seven samples measured reflection at
149.529 ms versus cached call contracts at 7.953 ms (18.8×). The bounded
128-entry weak-reference cache preserves callbacks, excludes positional-only
keywords, distinguishes bound/unbound methods and does not retain clients.
Plugin positional-handler adaptation remains lazy and outside this model path.

Local OpenAI-compatible profiles may explicitly set `supports_prompt_cache: true`
after verifying endpoint support for `prompt_cache_key`. The default omits the
field. Supported local loopback profiles receive a stable 64-character digest of
conversation namespace and model; remote/unscoped profiles omit it. This is a
routing hint, not evidence of KV reuse. Actual llama.cpp/Ollama prompt evaluation
was not measured: reuse also requires enabled slots/session settings and an
identical prefix. Native Ollama keep-alive is separate from the compatibility API.

Validation: 1,093 passed, 8 skipped, 142 subtests; cleanroom guard passed.
Security/concurrency review: **Severity: Medium; Confidence: High; Location:
`kitt/goals/scheduler.py::wake`; Problem:** loop closure could race notification.
**Impact:** shutdown could raise into a caller. **Secure fix:** suppress the runtime
error only if the same loop has closed; otherwise re-raise. **Validation:** both
closing-loop and live-loop-error regression tests pass. No unresolved concrete
findings in changed paths; approvals, capability intersection and sandbox remain
host-owned.

### Context application boundary — 2026-12-14

Pure token/routing/provider contracts, secret classification and tool/JSON parsing
now belong to `domain`; budget projection, envelope lowering, incremental token
accounting and durable eviction belong to `application`. Eviction consumes the
`ArtifactStore` protocol. Old modules were removed, with all internal imports
migrated. An AST gate rejects infrastructure dependencies in both layers, including
imports inside functions. The shared `kitt-protocol` contract package is allowed.

`benchmarks/token_context_boundaries.json`: the unchanged deterministic workload
still uses **23,554 estimated input tokens** (P0: 114,250; −79.4%), with one frozen
prefix across ten calls and the following turn. Help median **101.59 → 91.12 ms**,
**9 → 8 KITT modules**; three fresh processes, filesystem caches uncontrolled.
The timing difference is observational; the dependency and token invariants are
exact. Full combined integration proof: **1,112 passed, 8 skipped, 142 subtests**;
cleanroom, compileall and critical Ruff passed.

Security/concurrency review found no changed execution authority or persistence
ordering in this relocation. Eviction still persists before replacing content,
retains original evidence on storage failure, redacts before offload, and uses the
same bounded previews. Shared token estimates and parsing behavior are unchanged.
The broader turn orchestration and concrete infrastructure still need separation;
this is not a claim that the entire architecture migration is complete.

### Execution-owned lean argument contracts

The seven basic operations now disclose structured JSON contracts through
`runtime.capabilities`. Their defaults and bounds are shared with execution,
including the workspace byte cap and the tighter batch limits. The process
schema allows exactly the arguments accepted by its handler. Native tools stay
stable; discovery adds detail in the live transcript.

This correctness fix costs bytes when requested: the same seven-operation
capability query grew from **5,425 to 10,123 JSON bytes (+86.6%)**. Missing and
incorrect schemas are no longer treated as a token optimization. The measurement
is in `benchmarks/runtime_argument_disclosure.json`. It does not change the
23,554-token standard workload, which does not request discovery.

Focused validation: **24 passed, 5 subtests**. The integrated full suite with the
context boundary change passed **1,112 tests, 8 skips, 142 subtests**. Contracts
are descriptive: existing policy, approvals, workspace containment, sandbox and
output ceilings still enforce execution. No argument defaults are injected after
approval binding. Batch search applies the bounds its parser validates.

| Severity | Confidence | Location | Problem / impact | Secure fix | Validation |
|---|---|---|---|---|---|
| Medium | High | `kitt/runtime/read_batch.py` | Validated default search bounds were not forwarded, permitting a larger child result than disclosed. | Apply parser-owned read-only search defaults before child dispatch. | Batch dispatch regression plus full suite. |
| Low | High | `kitt/runtime/argument_contracts.py` | Duplicated file limits and query length rules could drift from execution. | Share the domain byte limit and enforce the same raw query length. | Contract/disclosure tests and existing bounded execution tests. |

The remaining native-tool limitation is explicit: `kitt_runtime` still exposes a
generic operation/arguments envelope; these detailed contracts arrive on demand.

### Provider and interface ownership

Provider transports now live in `kitt/adapters/providers`, with their shared HTTP
helpers kept outside the domain. `LLMRequest` belongs to `kitt/domain/providers.py`
and the `ModelProvider` port to `kitt/domain/ports.py`; the registry consumes that
port. CLI, TUI and JSON-RPC entry points live in `kitt/interface`. Import sites,
console entry points, subprocesses and patch targets use their new owners; the
old module paths have no compatibility wrappers. Observability is an adapter.

This is an ownership change, with no claimed token optimization. The unchanged
benchmark records **23,554 input tokens**, a **279-token system contract**, and
the same frozen prefix across calls and turns. Help: **100.79 ms**, **10 KITT
modules**, measured in three fresh processes with uncontrolled filesystem caches
(`benchmarks/token_provider_boundaries.json`). Full integration: **1,112 passed,
8 skipped, 142 subtests**; cleanroom, compileall and critical Ruff passed. An
additional AST gate rejects adapter imports of interface, composition or core.

Security review: the move changes no transport policy, secret handling,
authorization, approval binding, transaction ordering or resource ownership.
The larger turn coordinator still constructs concrete services; its application
boundary and the remaining persistence/workspace/execution placement remain open.

### Token Optimizer evaluation: consumed evidence

An independent adaptation of repeated-fetch reduction factors identical consumed
output while executing every read. The existing artifact store keeps each full
redacted result. The application now requires explicit host origin and successful
persistence, and rejects receipts saving less than 10%. The old separate
externalize/compact passes are consolidated into one persist-before-evict path.

The ten-read fixture (`benchmarks/context_receipts.py --check`) changes cumulative
tool-result input **17,395 → 14,902 (−14.3%)** and final context **1,330 → 703
(−47.1%)**, with **10/10** full results recoverable. These are host estimates from
an exact repeated-output fixture. The before measurement uses commit `f1dd29f`;
the workload hash and both measurements are committed. The CI gate requires at
least 10% cumulative reduction without workload drift.

The independent ten-call multi-file workload changes **23,554 → 23,356 input
tokens (−0.8%)**, or **−79.6%** against the immutable 114,250-token P0 baseline.
Its fixed system remains 279 estimated tokens and its prefix stays stable across
rounds and turns (`benchmarks/token_result_receipts.json`). Focused validation:
**28 passed, 2 subtests**, including the real turn loop and storage-failure paths.

See [the evaluation](TOKEN_OPTIMIZER_EVALUATION.md) for scope, existing mechanisms
reused, security findings and rejected additions. In particular, a model-facing
receipt cannot be supplied merely by copying its text into a user message, and
untrusted output cannot nominate its own recovery artifact.

### Local prefix probe

`benchmarks/local_prefix_cache.py` sent two synthetic requests to loopback Ollama
with an already-installed 850M tool-capable model. The same 336-byte minimal
system/tools serialization had the same hash in both requests. The real first
assistant message, including thinking, was included in the second request. No
workspace payload was sent. This is a small provider probe, **not** the full
KITT transcript or a production tool-calling quality test.

| Ollama measurement | Request 1 | Request 2 |
|---|---:|---:|
| `prompt_eval_count` | 198 | 206 |
| `prompt_eval_duration` | 127.394 ms | 7.935 ms |
| Model load | 2,454 ms | 270.174 ms |
| Generated tokens | 8 | 8 |

Both requests returned HTTP 200; neither emitted a tool call. Ollama had no
loaded models before and after the probe. Its metrics endpoint returned 404;
these counters/timings suggest reuse but **do not prove KV-cache reuse** or
measure reprocessed-prefix tokens. The script refuses a preloaded model and
unloads only its selected model afterward. Sanitized counters, request hashes
and exact hash scope are in `benchmarks/ollama_prefix_cache.json`. No further
inference requests were made for the atomic-output change.

Security review: the fixed temporary output path now uses a private staging
file and atomic replacement, avoiding symlink-following overwrites. Two artifact
tests verify target preservation, mode 0600, rollback and temporary-file cleanup;
critical Ruff and compileall pass. The probe uses no environment proxy or HTTP
redirect, and refuses non-loopback destinations.

### Recoverable search/list tables

`benchmarks/tool_views.json` records synthetic fixtures through the real
ArtifactStore. Exact detailed search rows, including surrounding lines, reduce
**718 → 552 tokens (−23.1%)**; 20 list entries reduce **365 → 292 (−20.0%)**.
The actual scoped recovery locator is included. A single-entry list remains
unchanged at 20 tokens and creates no artifact. Unknown shapes, failed storage
and projections below 10% savings preserve the original result. These isolated
tool-body numbers are not whole-turn measurements.

The existing default file summary now preserves all diagnostics and durable
match recovery. Its **718 → 240** comparison is against full matches, not the
previous unsafe summary. The old helper could discard context without archival
and report positive savings even when its output grew. This Medium-severity,
high-confidence finding is fixed by persist-before-lowering and exact emitted
serialization accounting; tests cover failed archival, no-gain bypass, complete
row reconstruction, real hydration, cross-conversation denial and handler output.

Final integrated proof: **1,137 passed, 8 skipped, 142 subtests in 30.97s**;
cleanroom, compileall, critical Ruff and `git diff --check` pass. Both the main
and repeated-result benchmark gates pass. `benchmarks/token_optimizer.json`
records **23,356 tokens** (unchanged by the search/list-only feature), **279**
system tokens, the same cross-turn prefix, and help **93.03 ms / 10 KITT modules**.
This fresh-process latency has uncontrolled filesystem caches.

## Explicit turn composition

`composition.turn.build_turn_processor` now assembles the coordinator's
collaborators. The AST comparison in `benchmarks/turn_service_assembly.json`
records **17 → 0** service constructions in `TurnProcessor.__init__`; execution,
architect and summary model clients use the injected factory. Ordinary runtime
composition continues to supply the shared context engine and repository index.
The standalone path previously created a separate engine for the coordinator and
registry; it now shares one and rejects conflicting injected engines before
allocating services. Disabled persistence now gives the standalone registry an
in-memory index. A failed build closes its owned index, preserving borrowed ones.

The direct default-constructing `TurnProcessor(...)` API was intentionally removed:
callers use `build_turn_processor(...)` or provide all constructor collaborators.
No compatibility wrapper or new dependency was added. Remaining orchestration
methods still have concrete dependencies; complete architectural separation is
not claimed.

Validation: **1,141 passed, 8 skipped, 142 subtests in 31.09s**, including standalone
identity, disabled persistence, conflicting-engine rejection, failure cleanup,
concurrent conversations, cancellation and fail-closed tool journal tests.
Cleanroom, compileall, critical Ruff and whitespace checks pass.
`benchmarks/token_turn_services.json` preserves **23,356** estimated input tokens,
**279** system tokens and the same cross-turn system/tools prefix. Help measured
**100.23 ms / 10 KITT modules**; filesystem caches remain uncontrolled and no
latency improvement is claimed.

Security/resource review: **Medium severity, high confidence** — the previous
standalone constructor built separate coordinator/registry context engines, with
different persistence settings. This duplicated context ownership and could keep
an on-disk registry index with persistence disabled. Explicit shared assembly,
an in-memory index and identity/cleanup tests fix that inconsistency. Authorization,
single-use approvals, sandbox, scoped artifacts and secret handling retain their
existing execution paths. No shared mutable factory singleton was introduced.

## RustingStrata continuation — native response authority

Baseline `69349a46`: 1,141 tests passed, eight environment-dependent skips and
142 subtests; compileall, cleanroom and both deterministic benchmark gates passed.
The unchanged launcher served RustingStrata 1.8.1 (`1e07b24a`), alias `qwen4`,
Qwen4-35B-A3B-abliterated-UD-IQ2_XS, context 65,536, KV q4, chunk 256,
reasoning low / budget 1,024, on an RTX 2060 (6 GiB). No competing instance
was present. Full private logs live outside the checkout.

The initial real turn read a disposable `hello.txt` through a native tool call.
Three requests carried 1,033 / 1,162 / 1,379 prompt tokens, with respectively
0 / 1,029 / 1,280 cached tokens reported by the server usage log. This is actual
per-request KV reuse, separate from the deterministic host estimate. System/tools
hash stayed constant. The old adapter dropped cache details and timings.

The response's fenced file content was then interpreted as another tool proposal.
The plan denied that write; it did not happen. Native-tool turns now accept only
explicit tool envelopes and skip the legacy prose-to-patch finalizer. Text-only
fallback remains for profiles without a native tool surface.

| Severity | Confidence | Location | Problem | Impact | Secure fix | Validation |
|---|---|---|---|---|---|---|
| High | High | `core/turn_tool_loop.py`, `core/turn_finalization.py` | File examples/prose could become mutation proposals despite a native tool surface | With write authority, a quoted answer could overwrite a workspace file | Require explicit calls and disable prose patch inference for native turns | Real read exposed the proposal; three autonomous regression cases cover fences, XML-like text and SEARCH/REPLACE |

This is the first continuation slice, not completion of the integration matrix,
architecture migration or contrastive coding learning.

### Operator state isolation review

| Severity | Confidence | Location | Problem | Impact | Secure fix | Validation |
|---|---|---|---|---|---|---|
| Medium | High | `security/private_state.py`, global provider/skill/plugin paths | Several defaults ignored the existing credential-store KITT_HOME override | A supposedly isolated integration run could load or update personal KITT state | Resolve defaults through the existing private-state owner; reject home/root and symlink ancestors | 25 provider/auth/skill/turn isolation tests passed; HOME unchanged, dedicated state remains 0700 |

No persistence format or workspace identity changes. Explicit constructor paths
retain precedence. Existing private-directory owner/permission checks and secure
writes remain in place. No dependency or new store was added.

### RustingStrata usage transport

The adapter now preserves bounded numeric cached-token details and server timing
fields in both SSE and nonstream responses. The existing single cache-observation
writer records actual prompt/completion/cached/new-prefill counts and timings,
with request identity. Prompt-prefix token cost remains explicitly an estimate.
Known token-count fields preserve only bounded integers through redaction;
credential keys, string values and arbitrary provider fields remain redacted or
excluded. No second metrics store/writer or assumed server cache key was added.

A real read after the native-response fix completed in two requests and one
successful `repo.read`, returning `KITT_REAL_READ_4927` in a fenced final answer
without proposing a write. Requests contained 1,033 / 1,162 prompt tokens and
1,029 / 1,029 actual cached tokens; server prefill was 246.319 / 1,215.758 ms and
decode 11,915.926 / 10,241.002 ms. The first request was already warm from preceding
probes, so these numbers are not a cold-start or comparative throughput claim.

| Severity | Confidence | Location | Problem | Impact | Secure fix | Validation |
|---|---|---|---|---|---|---|
| Medium | High | `adapters/providers/backends/openai_chat.py` | Cache details/timings were discarded | Host could not distinguish measured KV reuse from estimates | One numeric allowlist shared by streaming and nonstream adapters | Both wire forms and malformed telemetry tests |
| Medium | High | `domain/redaction.py` | Every field containing `token` was treated as a credential | Actual cache counts disappeared from durable events | Permit exact known counter names only for bounded integers | Credential/string-key regression plus real turn callback persisted once |

An intermediate live call exposed a callback request-id scope error introduced
in this slice. The corrected scope is covered by a real turn regression and the
successful live read above. Failed attempts are not counted as successful proof.

### Incremental reversible automatic compaction

A second consumed increment preserves the previous summary's entry ID, bytes and
place in the active prefix. Two old summaries can later form tier 2 when their
combined token mass dominates the eligible fresh portion. New checkpoint artifacts
retain structured source entries, not just concatenated text, and context includes
existing artifact recovery handles. Higher tiers carry forward the prior explicit
constraints, pending work, errors and validation state. A complete live turn stays
verbatim if the recent-tail boundary would cut it.

| Severity | Confidence | Location | Problem | Impact | Secure fix | Validation |
|---|---|---|---|---|---|---|
| Medium | High | `compaction/service.py` | Every fold rewrote all older summaries, and source artifacts lost role/payload structure | Unnecessary prefix churn; weaker exact recovery | Fold only fresh consumed increments, use mass-based higher tiers, persist structured source JSON | Incremental ID/payload stability, tier-by-tier recovery, cross-conversation rejection and live-turn protection tests |
| Medium | High | `history/context_builder.py` | Compaction recovery refs were persisted but absent from model context | Model could not name the existing artifact to retrieve it | Include scoped artifact locators in the historical summary | Checkpoint ownership/hash/payload test and context locator assertion |

Existing stale-head and ledger-failure tests still cover atomic rollback. Sources
remain immutable; recovery does not mutate the active head. No new worker/store was
added, and the existing bounded queue, duplicate suppression and shutdown remain.
Artifact creation still precedes the CAS transaction, as before; an abandoned
checkpoint can remain after a stale fold. This is a storage-retention limitation,
not permission to delete the original history. The policy does not claim perfect
semantic summaries or a measured provider-cache cost optimum.

Validation after this slice: 1,153 passed, 142 subtests passed, eight unchanged
environment-dependent skips (Docker/autopilot/container, QEMU cloud-localds,
explicit Ollama preparation). Compileall, production-source cleanroom and critical
Ruff passed. Both deterministic benchmark gates passed separately from the real
read evidence; neither mock benchmark proves model quality or live KV savings.

### Fallback repository search (2026-12-14)

The first expanded live run is rejected as integration evidence: its execution
client used qwen4, but the standalone harness left the router/classifier at its
Ollama defaults. A classifier 404 activated the deterministic fallback. That
exposed an independent fallback-plan omission: implementation and container-test
plans allowed repository reads but excluded search. Both fallback branches now
include the existing search tool. Explicit caller/child capabilities, role
intersection, approval and path policy continue to constrain execution.

| Severity | Confidence | Location | Problem | Impact | Secure fix | Validation |
| --- | --- | --- | --- | --- | --- | --- |
| Medium | High | `context_filter/fallback.py:generate_plan` | Mutation/container fallback omitted search | Discovery failed closed and model spent requests compensating | Include the existing bounded search tool in those repository plans | Fallback capability regression covers implementation/debug/container tests and absence of network capability |

No persistence format, shared mutable state, process lifetime or query bounds
change. The live harness must configure every used route explicitly before its
next run; the rejected run is retained privately, not counted as a pass.

### Inline contracts from one source (2026-12-14)

`runtime.argument_contracts.lean_argument_guidance()` renders the seven inline
operations, their fields, and the bounded batch entry shape from the contracts
already consumed by discovery/execution. Native `request.tools` remains the
single generic function; text fallback consumes the same rendered guidance and
wire schema. No conditional/duplicated native schema was added.

The unchanged deterministic ten-call workload now estimates 24,166 input tokens
versus 23,356 before this rendering (+810, or +81/request); this remains 78.85%
below the historical 114,250 baseline. System prompt: 360 estimated tokens;
startup median 158.49 ms, ten KITT modules. System+tools hash remains identical
across all ten requests and the follow-up turn. These are host/mock measurements,
not provider usage or a cache-improvement claim. Evidence is the reproducible
`benchmarks/token_regression.py --check` output.

Security/resource review: rendering uses the fixed execution-owned dictionaries,
performs no IO, introduces no mutable cache or ownership change, and preserves
approval/capability enforcement. A regression changes a contract field and proves
that the inline renderer follows it; existing schema/fallback tests also pass.
No additional concrete security/concurrency/data-integrity defect was found.

### Isolated coding learning trials (2026-12-14)

The existing `LearnService.probe` now accepts a bounded Python `fixture` in place
of the exact-answer guardrail. CLI composition injects `run_coding_trial`; normal
turns do not import this module or invoke a refiner. Both arms use the same task,
fixture digest, provider and native turn pipeline, with disposable workspaces,
six execution requests/eight tool actions/600 seconds per arm, no provider retry,
no failover and recursion budget zero. A separate host-controlled unittest command
requires strong network-isolating sandbox execution before and after the turn.
Initial tests must fail; final tests must pass without changing test sources,
Python file layout or the nonzero test count. Fixture changes between arms cannot
support a refinement. The existing intervention/artifact/refiner/undo path remains
shared with tool-free probes. Temporary files, indices, DB and per-trial private
workspace state are closed/removed even on rejection; borrowed clients stay open.

| Severity | Confidence | Location | Problem | Impact | Secure fix | Validation |
| --- | --- | --- | --- | --- | --- | --- |
| Medium | High | `composition/learn.py:run_coding_trial` validation | Timestamp pyc can reuse pre-edit code for same-size edits within one second | Incorrect learning outcome despite changed source | Independent verification uses a fresh external pycache prefix with bytecode writes disabled | Actual turn changes `a-b` to same-size `a+b`; real bubblewrap test fails before and passes after |

Focused proof: 24 learn/architecture tests passed, including real strong-sandbox
verification, test-tampering rejection, fixture drift, recursion/retry rejection,
unsafe paths, missing sandbox, application/history/undo and state cleanup. The
scripted model in that check is deterministic; this is not live Qwen4 learning
proof. The separate opt-in live experiment remains required. No new dependency,
store, global configuration change or authorization bypass was introduced.

### Complete observational requests without inventing pending work

| Severity | Confidence | Location | Problem | Impact | Secure fix | Validation |
| --- | --- | --- | --- | --- | --- | --- |
| Medium | High | `core/turn_tool_helpers.py:_tool_feedback_suffix` | First read-only feedback implied that a write was still required | Qwen repeated successful reads until the bounded stall checkpoint | Tell the model to answer and stop when the receipt fulfills the request; retain the confirmed-mutation requirement for requested writes | Read/list/search/batch feedback regression and real two-turn read/automatic-compaction experiment |

The change modifies host guidance only. Capability intersection, approval binding,
mutation checks and stall limits stay enforced. It adds no state, IO, worker or
resource lifetime. The live fixture uses synthetic consumed history: host history
estimates decreased from 23,131 to 4,384 tokens with exact source recovery and two
completed native-read turns. These estimates do not measure provider cache savings.
The original negative capture is retained: its verifier compared context and
execution contracts together. Independent verification rehashed each serialized
contract and confirmed stability within each route. Evidence remains under the
private `/tmp/kitt-rustingstrata-evidence` directory until a sanitized report is
committed. The wider Lean mission, especially architectural migration, is open.

### Visible automatic-maintenance failure

| Severity | Confidence | Location | Problem | Impact | Secure fix | Validation |
| --- | --- | --- | --- | --- | --- | --- |
| Medium | High | `core/turn_finalization.py` automatic scheduling | Scheduling exceptions were silently swallowed | Background compaction could remain degraded without diagnosis | Emit one warning containing the exception class; preserve the completed foreground turn and original history | Real composition with a failing maintenance dependency completes, keeps the active head, emits the warning and excludes synthetic private exception text |

23 focused compaction/feedback/lean tests passed. The warning includes no history,
exception message or traceback. It changes neither scheduling thresholds nor
resource ownership, transaction/CAS behavior, bounded queueing or permissions.

### Enforce the coding-probe execution wallet

| Severity | Confidence | Location | Problem | Impact | Secure fix | Validation |
| --- | --- | --- | --- | --- | --- | --- |
| High | High | `composition/learn.py:run_coding_trial` | Standalone composition set limits without installing the runtime journal that creates the execution wallet | A live comparison ran eight/seven execution requests before rejecting the outcomes | Install the existing native runtime lifecycle, use its actual wallet snapshot for call counts and keep local semantic planning identical in both arms | A scripted model performs six distinct mutations; a seventh request is blocked before transport. 40 learn/budget/architecture tests pass |

The earlier real two-arm experiment corrected both modules and passed independent
strong-sandbox tests, but was rejected as noncomparable and applied no refinement.
Its negative evidence remains private and unchanged. The wallet now enforces
six model calls/eight tools/600 seconds rather than checking only after execution.
No second budget implementation, retry allowance, new dependency or global state
was added. Existing durable journal, cancellation, capability and cleanup paths
remain shared with ordinary runtime execution. Prepared-request records remain
host estimates; actual call counts come from the execution wallet, not record count.

### Execution-journal error boundary

| Severity | Confidence | Location | Problem | Impact | Secure fix | Validation |
| --- | --- | --- | --- | --- | --- | --- |
| Medium | High | `evidence/ledger.py:flush`, `core/turn_tool_loop.py` | The turn loop knew SQLite exceptions and flush swallowed all failures | An action could proceed after a failed journal checkpoint; storage diagnostics could expose internal exception text | The persistence owner translates OS/SQLite errors to `ExecutionJournalUnavailable`; the actual reservation/completion port is in domain; flush failures propagate | Actual missing-table SQLite failure and injected read/write/flush failures are translated; a failed reservation prevents mutation; failed completion stops after one mutation and before another model request |

37 focused ledger/turn/architecture tests and two subtests pass. Reservation and
completion retain existing parameterized SQL, transaction ordering, stable IDs,
replay checks and bounded payloads. Error messages expose neither query nor path;
the original exception remains chained for controlled diagnostics. A completion
failure keeps the durable reservation unresolved and explicitly requires inspection
before retrying. No extra IO, lock, database or retry was introduced. This closes
one real dependency boundary; the remaining turn/application migration is open.

### Read requests must not acquire implementation requirements

| Severity | Confidence | Location | Problem | Impact | Secure fix | Validation |
| --- | --- | --- | --- | --- | --- | --- |
| High | High | `context_filter/fallback.py:DeterministicFallbackPlanner.generate_task` | Unclassified file requests defaulted to IMPLEMENT | A real CLI read triggered the completion guard to demand a write and the model changed the disposable fixture | Default to ASK unless an existing explicit intent rule establishes a different task; existing mutation rules and creation verification remain | Read/list/search regressions reject mutation requirements and write tools; real CLI reads in two requests with all fixture files unchanged |

The earlier CLI capture is rejected despite its weak harness success flag: it
checked quoted output without checking file preservation. The strengthened check
requires every fixture source to remain identical. The fix changes only the
fallback label: no permissions, approval checks, filesystem checks, retries,
resource ownership or concurrency mechanisms were relaxed. Ambiguous local-only
requests now require an explicit action rather than receiving write authority by
default. Full validation: 1,179 passed, 8 environment skips, 145 subtests passed.

### Opt-in live evidence harness

`benchmarks/rustingstrata_e2e.py` uses the actual provider adapter and native turn
composition, isolated state and disposable files against an already resident
loopback `qwen4`. The explicit CLI case runs the official entry point and runtime.
Coding/learning verification independently runs unchanged tests inside the strong
sandbox. Learning reuses the intervention/refiner pipeline and verifies undo.
The manual `rustingstrata-live` workflow never starts or reconfigures the server.

Capture records serialized request hashes/bytes, stable system/tool hashes,
bounded server usage/timings, TTFT, SSE completion and native function names.
Persisted bodies are redacted; thinking is retained only in memory for the
append-only wire control and is replaced before capture persistence. Output uses
the existing private atomic JSON writer. CLI retries follow ordinary CLI policy;
standalone harness clients disable retries. Synthetic capture tests validate the
observer only; live results are separately identified in
`benchmarks/rustingstrata_live_evidence.json`.

Security/resource review: endpoint/model assertions and disabled metadata
redirects/proxies retain the local boundary; native allowlists, capability
intersection, journal wallets and sandbox checks remain enforced. ExitStack and
temporary directories close owned resources on failure; borrowed clients remain
owned by their caller. The control caps accumulated generated text at 128 KiB
per response and executes no host actions. No new dependency or background service
was introduced. CI is dispatch-only with read-only repository permissions.

Evidence limits: seven operations were proved before the harness wallet wiring
was added; the budgeted learning and CLI runs exercise the actual enforced wallet.
The compaction fixture is synthetic consumed history, and its original verifier
mistakenly compared different routes; an independent source-hashed verification
records the correction. The append-only control starts its own conversation using
the actual KITT contract; it is not an end-to-end counterfactual of KITT eviction.
Only 8K client cache control is covered here; the server remained at 65,536.
Architectural migration and the remaining broader Lean acceptance cases are open.

## v1.1 local-first — final results (F0 baseline vs F6)

Consolidated definition-of-done table for the v1.1 local-first mission.
Benchmark numbers are `benchmarks/local_turn.py` deterministic
pseudo-tokenizer mock accounting (no live server): the F0 baseline is
the originally recorded `local_turn_baseline.json` (text route,
`kitt-prompts/3`, source commit `e1de445`); the final column is the
re-recorded baseline at F6 (`kitt-prompts/6`) plus the restricted-route
run of the same script. The benchmark itself evolved with the mission
(the packed scenario now packs four real `repo.read` actions instead of
one `repo.batch_read` counterfactual, and tool instructions got leaner),
so input-token deltas mix production and fixture changes; rounds,
malformed frames and prefill comparisons within one script version are
the strict signals. Main-turn prefill does not fall: receipt rewrites
of consumed tool results still invalidate KV reuse past the rewrite
point, by design (bounded context over cache hits).

| Measurement | F0 baseline | Final (F6) |
| --- | ---: | ---: |
| Main turn, text route | 10 rounds, 45,793 input, 7,806 prefill, 2 malformed | 10 rounds, 24,886 input, 8,492 prefill, 2 malformed |
| Main turn, restricted route (F1) | — (route did not exist) | 8 rounds, 18,254 input, 8,153 prefill, 0 malformed |
| Packed discovery, text route | 5 rounds, 23,005 input, 7,251 prefill | 5 rounds, 10,340 input, 4,648 prefill |
| Packed discovery, restricted route | — | 5 rounds, 10,171 input, 4,627 prefill, 0 malformed |
| Alternating conversations prefill, 1 → 2 slots (F2) | — | 11,746 → 7,580 restricted (11,968 → 7,638 text) |
| llama.cpp pinned append-only prefill, 1 → 2 slots (F2) | — | 2,160 → 840 |
| num_ctx sent, packed turn, 16,384 window (F4) | 16,384 every round | 4,096–6,144 (KV proxy −62.5% at max) |
| Held-out estimate error, new session (F4) | 25.87% | 0.0% (persisted median 1.3476, true 1.35) |
| Thinking tokens on action rounds, mock (F4) | 268 counterfactual | 0 |
| deepcopy calls per 5 round paths (F5) | 20 | 0 |
| Import `kitt.composition.runtime` (F5) | 602.0 ms / 299 modules | 78.3 ms / 3 modules |
| Runtime import + build modules (F5) | 333 | 297 (289 by the F6 gate probe) |
| `kitt --help` in-process (F5/F6) | 89.3 ms / 10 modules (F0 record) | 88.7 ms / 10 modules |
| Tiny-tier guidance tokens, structured (F6) | 172 (small-tier prose) | 106 (schema + 1 example, −38%) |
| Tiny-tier guidance tokens, text (F6) | 145 | 120 (−17%) |
| Tiny 4k mock malformed frames (F6) | — | restricted 0; text 2 injected, 2 recovery rounds |

Regression gates for these numbers run locally in ~2 s and exit
non-zero on failure (prefix-hash stability incl. tight budget,
packed input/prefill ceilings on both routes, startup module/time
budgets, restricted malformed frames = 0):

```bash
.venv/bin/python -m kitt.metrics.gain_report          # or --json
.venv/bin/python benchmarks/local_turn.py --no-startup --check
```

Shell-first update: since 2.1.0 the restricted route is the
schema-enforced shell/final envelope, so the benchmark's restricted
mode now measures that route (shell contract in the frozen prefix, no
tool definitions on the wire, scripted steps as real `sh -c` scripts,
the pack as one batched script). Measured packed discovery on the
restricted route: 10,171 → 6,947 input, 4,627 → 3,603 prefill, still
5 rounds and 0 malformed frames; the gate ceilings were tightened to
~5% above the new values (7,300 / 3,800). The text-route baseline was
re-recorded at the same time (packed 10,340 → 10,784 input from prompt
evolution since F6; its ceilings are unchanged).

CI note: no workflow file was edited for F6 (the GitHub App may not
have workflow-write permission); add the two commands above as a step
in `pr-checks.yml` to enforce the gates in CI. Until then they are a
local gate, also reachable in-session as `/gain gates`.

## v1.1 local-first — F2 llama.cpp server

llama.cpp is a first-class local provider (`llamacpp`, default
`http://localhost:8080`). Discovery uses the same descriptor interface as
Ollama's `/api/show`: `GET /props` is parsed defensively
(`default_generation_settings.n_ctx` is the per-slot context actually
allocated, `total_slots`, model/template/modalities when present) and
merged over `/v1/models`. A generic local backend that turns out to be
llama.cpp is promoted only when `/props` answers in the expected shape;
any failure (absent endpoint, timeout, garbled shape) keeps the previous
behaviour with no error surfaced. LM Studio discovery additionally reads
the native `/api/v0/models` `loaded_context_length` (the runtime
allocation, preferred over `max_context_length`) with the same fail-safe.
vLLM needs no special code: its automatic prefix caching (APC) reuses the
byte-stable frozen prefix across requests, so the stable-prefix work is
the whole integration there; no slot or grammar fields are sent to it.

Route decision: on positively identified llama.cpp, grammar-constrained
decoding (GBNF generated from the action-envelope schema) is preferred
over `response_format` JSON Schema. llama.cpp converts schema to grammar
server-side anyway, so the schema route only adds a build-dependent
converter; the generated grammar is deterministic and host validation of
the decoded envelope is identical. Ollama/LM Studio/vLLM keep the schema
route; native tool calling still wins wherever discovery certifies it
(`/props` alone does not certify tool calling, so it stays off there).

Requests to a proven llama.cpp server carry `cache_prompt=true` and a
pinned `id_slot`: the slot is chosen by conversation hash modulo the
discovered slot count, probing past slots owned by pinned/held
conversations so two alternating conversations keep distinct slots
whenever capacity allows. A slot stays reserved while a request is in
flight and for a bounded hold afterwards (tool execution, pending
approval; explicit hold/release is available on the client), then
becomes evictable under pressure from other conversations. With one
slot, conversations share it and the server re-prefills on switch —
degraded cost, never an error. With an unknown slot count, no `id_slot`
is sent and the server picks the slot; `cache_prompt` still reuses the
longest matching prefix. Exact input counting uses `POST /tokenize`
once per distinct whole-request text the token ledger estimates (hash
cached, never per message), replacing the character-ratio heuristic for
that backend; the count covers request content, not chat-template
markers, and any failure falls back silently to the calibrated
heuristic.

Server tuning trade-offs (operator-side; KITT does not start or
reconfigure the server):

- `--parallel N` / slots: each slot is an independent KV cache. More
  slots keep alternating conversations resident but split the context
  budget and memory; size `--ctx-size` as slots × per-conversation
  context you actually need, since discovered `n_ctx` is per slot.
- KV cache quantization (`--cache-type-k q8_0 --cache-type-v q8_0`)
  roughly halves KV memory versus f16 at a small quality cost, which is
  usually what makes a second slot or a larger context fit; it does not
  change prefill token counts, only residency.
- `--ctx-shift` lets a full slot roll its window instead of erroring;
  it silently drops the oldest tokens, which breaks prefix identity and
  can drop the frozen contract from the model's view. Prefer KITT's
  budgeted compaction/receipts and leave ctx-shift off for agent turns,
  or treat it as a last-resort safety net only.
- A byte-stable prefix is what makes any of this pay: history rewrites
  (consumed-result receipts) invalidate KV reuse past the rewrite point
  regardless of pinning, as the benchmark below shows.

Measured (`benchmarks/local_turn.py --mode restricted --no-startup`,
deterministic pseudo-tokenizer; mock slot accounting, no live server):

| Scenario | Input | Prefill charged | Evictions |
| --- | ---: | ---: | ---: |
| Main turn, 8 rounds (receipts rewrite history) | 17,726 | 8,087 | 0 |
| Alternating conversations, 1 slot | 11,350 | 11,350 | 5 |
| Alternating conversations, 2 slots | 11,350 | 7,448 | 0 |
| llama.cpp pinned, append-only, 1 slot | 2,160 | 2,160 | 5 |
| llama.cpp pinned, append-only, 2 slots | 2,160 | 840 | 0 |

In the pinned append-only scenario, round 2+ prefill is exactly the new
delta (60 tokens/round in the fixture); the main turn's prefill stays
dominated by receipt rewrites, unchanged by F2. These are mock-accounting
numbers proving slot assignment and reuse logic, not live-server
latency or KV measurements. (Historical F2 measurement; later phases
moved the main/alternating totals — see the final table above.)

## v1.1 local-first — F4 calibration, on-demand num_ctx, think-off

Persisted calibration: every real usage observation still feeds
`TokenLedger.observe_request`/`configure()` in-session, and the observed
factor is also recorded in the existing private-state JSON mechanism
(`$KITT_HOME/calibration/token-calibration.json`, locked atomic update,
no new database) keyed by a digest of backend + endpoint + model +
quantization (quantization from Ollama `/api/show` details, or parsed
from the llama.cpp `/props` GGUF file name; absent either, the key
degrades to model-only). Only factor samples (bounded rolling window
of 16), their count and a timestamp are stored — never prompt content.
Samples outside the sane 0.5–2.0 range are discarded and the rolling
median is trusted only after 3 samples, so one outlier cannot poison
later sessions; a new session/conversation starts from that median
(the per-conversation calibration event remains the fallback until the
store earns trust). Exact `/tokenize` counting (F2) still replaces the
heuristic where available.

On-demand `num_ctx` (Ollama, the only backend taking a per-request
context size on the wire; llama.cpp `n_ctx` is server-allocated, so
there is no equivalent field): the turn passes its own input projection
(the calibrated ledger estimate it already computes for budgeting — no
second estimate) and the client sends
`num_ctx = min(effective window, ceil((projection + output reserve) / 2048) * 2048)`,
floored at 2048 and never below projection + reserve unless the window
itself is smaller. Calls without a projection (auxiliary calls) keep
the full window. Trade-off: Ollama allocates KV cache for `num_ctx`, so
a smaller value frees VRAM for more GPU layers (or a second resident
model) on small turns; the cost is that changing `num_ctx` can make
Ollama reload the model / drop KV reuse. The sent value is therefore
stabilized grow-only within a turn (rounds never shrink it; growth past
a 2k step can still reload once), and a new turn may shrink again —
one possible reload at turn start in exchange for reclaiming VRAM.
Sizing from the first round's projection plus the output reserve and
2k rounding keeps most turns on a single allocation.

Think-off: for discovered hybrid reasoning models (`thinking`
capability, e.g. qwen3) in tiny/small tiers (window ≤ 8192), action
rounds (tool definitions present) default to `think=false`; the final
no-tool synthesis keeps the historical small-local `think=false`, and
an explicit caller value or profile `think` config always wins over
both defaults. Consumed `<think>` blocks are stripped at the client
wire boundary for local profiles on every route (native-tool
normalization already stripped them; the text route and recovery
appends could previously re-send them), so reasoning never re-enters
history.

Measured (`benchmarks/local_turn.py --mode restricted --no-startup`,
deterministic pseudo-tokenizer; mock accounting, no live server). All
pre-F4 deterministic metrics are unchanged (packed discovery: 5 rounds,
10,171 input, 4,627 prefill); the new `f4` block reports:

| Measurement | Before | After |
| --- | ---: | ---: |
| num_ctx sent, packed turn (window 16,384, reserve 1,536) | 16,384 every round | 4,096, 4,096, 6,144, 6,144, 6,144 |
| KV allocation proxy at max sent | 16,384 | 6,144 (−62.5%) |
| Held-out estimate error, new session (true factor 1.35, 4 samples) | 25.87% (factor 1.0) | 0.0% (trusted median 1.3476) |
| Thinking tokens on 4 action rounds (mock) | 268 counterfactual | 0 |
| Thinking tokens re-entering history after strip | — | 0 |

These are mock-accounting numbers proving sizing, persistence and
think-default logic, not live-server VRAM, reload or latency
measurements; the num_ctx value is a VRAM proxy, since the mock's token
counts do not change with it.

## v1.1 local-first — F5 deepcopy, lazy startup, frozen prefix

Task plan (B2): the coordinator now caches one immutable plan snapshot
keyed by ledger event sequence. Round paths (`context`, `host_state`,
verification projection) read the snapshot with zero copies and reattach
the host-state segment only when its digest changes; writers copy-on-write
(JSON structural copy of the bounded plan contract) and public returns
(`inspect`/`next`/submit/patch) hand out isolated copies. The snapshot is
the ledger's stored (redacted) payload, never the raw pre-append plan.
Measured with a counting `copy.deepcopy` monkeypatch over 5 rounds of
`context` + `host_state` with an active plan: **20 → 0 deepcopy calls**
(4 per round before). No deepcopy remains on the round path; a fallback
copy exists only for non-JSON foreign ledger payloads at the isolation
boundary.

Startup lazy: importing `kitt.composition.runtime` no longer loads the
turn processor, registry, TUI, RE/VM, dreaming, extensions or learn
subsystems (PEP 562 lazy exports; build-time imports inside `build()`).
Optional subsystems — surfaces, backend IR, harness refiner, goal and
wake schedulers — are constructed by factories at first use (registry
lazy proxy for tool handlers, `start()` for schedulers), mirroring
dreaming/extensions; shutdown never constructs a service just to stop
it. Package `__init__` exports for harness/children/goals/queueing/
compaction/surfaces/backend_ir/scheduling are lazy, and `SkillManager`
imports the TUI prompt only for interactive configuration, so
`prompt_toolkit` and `kitt.interface.*` are absent from the first-turn
path. The provider circuit pool is built only when failover is enabled
(`runtime.provider_pool` is `None` otherwise).

Measured with `benchmarks/local_startup.py` (5 fresh processes per
revision, median; raw samples in `benchmarks/runtime_lazy_f5.json`).
Filesystem caches uncontrolled; module counts are exact, timings
indicative:

| Measurement | Before | After |
| --- | ---: | ---: |
| Import `kitt.composition.runtime` | 602.0 ms / 299 kitt modules | 78.3 ms / 3 modules |
| Import `kitt.core.turn_processor` | 355.4 ms / 125 modules | 361.9 ms / 125 modules |
| Runtime import + build (persistence off) | 589.5 + 49.2 ms / 333 modules | 100.5 + 452.1 ms / 297 modules |
| Interface modules after build | 3 | 0 |

Build time rises because imports deferred from module load now happen
inside `build()`; import+build total falls 638.7 → 552.6 ms median and
the first-turn module count falls 333 → 297 (−10.8%). The remaining
modules are the turn core itself (adapters, tools/registry, context,
security, children, compaction, native) that the first local turn
actually uses; deferring those would require splitting the tool
registry/turn processor, which F5 does not attempt. Schedulers and the
goals executor subtree load at `start()`/first goal use instead.

Frozen prefix (A6): audit of `turn_context.py` found only the constant
execution contract and loadout-dependent tool definitions/instructions
in `FROZEN_PREFIX` (capability snapshot is forced empty there; execution/
planning/mandatory constraints, formatting, weak-model guidance and pack
guidance live in live/session segments). The builder now never truncates
or drops frozen-prefix segments to fit `max_tokens`, which varies with
prompt length; the live zone absorbs the variance and a required live
segment that no longer fits raises explicitly instead of the prefix
being silently shrunk. Measured `sha256(system+tools)` for the benchmark
loadout: before, `max_tokens` 700/500/300 each produced a different hash
(`bf41a7de…`, `4faae072…`, `4c35f1d4…`) versus unbounded `3748bf5c…`;
after, all budgets and 4k/8k windows with short vs long prompts produce
the unbounded hash. The former strict-xfail in
`tests/test_prefix_stability.py` is now a plain assert. Intentional
break: on windows too small for the whole frozen prefix plus required
live contract, the turn fails explicitly rather than dispatching with a
truncated tool schema.

Benchmark regression check (`benchmarks/local_turn.py --mode restricted
--no-startup`): packed discovery unchanged at 5 rounds, 10,171 input,
4,627 prefill.

## v1.1 local-first — F6 tiny contract, economic warm, gates

Tiny tier (window ≤ 4k): weak-model guidance is now rendered by one
tier-parameterized renderer (`render_weak_model_guidance`). Non-tiny
tiers keep the numbered-steps guidance byte-identical; tiny gets the
action schema plus one canonical few-shot example and the never-invent
rule, with no numbered prose (`kitt-prompts/6`). Measured guidance
cost (benchmark pseudo-tokenizer): structured 172 → 106 tokens
(−38%, 607 → 271 chars), text 145 → 120 (−17%, 513 → 304 chars). Mock
format errors at a 4k window (`tiny` block of the benchmark):
restricted packed 5 rounds, 9,171 input, 3,890 prefill, **0 malformed
frames** (constrained decoding cannot emit a malformed frame; the
shorter contract does not change that); text main 10 rounds, 19,347
input, 4,938 prefill, 2 injected malformed frames / 2 recovery rounds
— the same injected rate as the 16k text route, i.e. the shorter
contract did not measurably raise format errors in the mock. A live
tiny model could still behave differently; that needs a real-model
eval, not this mock.

Economic warm: a session preload (one minimal loopback or explicitly
trusted LAN request) starts in the background after the first turn's
host-only frozen prefix is assembled, only when the documented
token-equivalent economics pay:
`expected_miss = miss_probability × prefix_tokens` must beat
`warm_cost = 32 + (1 − use_probability) × prefix_tokens`
(`warm_decision` in `domain/local_model.py`; cold session defaults
0.8/0.9, so a ~600-token prefix warms at 480 > 92, a 40-token prefix
or a known-resident model at miss 0.05 does not). At most once per
session per 25-minute residency window; a model warmed recently by
another session lowers the miss probability to 0.05. Ollama receives
the documented empty-prompt model load with extended
`keep_alive=30m` (regular turns keep 10m); OpenAI-compatible local
servers receive a 1-token ping carrying only the host frozen prefix
(if supplied) as system content, with `cache_prompt` and the pinned
`id_slot` when the server is proven llama.cpp. No user content is ever
sent, the timeout is 2 s, the call runs on a daemon thread, and every
failure is silent. Warm races the first inference request deliberately,
so a residency or TTFT gain is not guaranteed. The host portion of the
first request is shared; chat-template wrappers, tools and live
messages can still create a prefix boundary.

Approval pinning: the F2 client hold/release is now wired in the core.
Creating a pending approval (both the tool-approval and the
apply-patch finalization paths) pins the conversation's cache slot;
consumption, cancellation, invalidation and authority-change paths
release it. Holds are tracked per turn on the processor, so a double
hold or unpaired release cannot unbalance the slot refcount, and a
missing/failing client never breaks approval. Grant-mismatch resumes
keep the hold, since the pending action still exists.

Gates: `kitt/metrics/gain_report.py` now carries the executable
ceilings (see the final-results section above for the command and the
CI note). `benchmarks/local_turn_baseline.json` was re-recorded at F6
(text route, for comparability with the F0 record; source commit is
the pre-F6 HEAD since F6 itself is uncommitted at recording time) and
`--check` is green. The stale F0 `known_gaps` entry (frozen-prefix
truncation under tight budget, fixed in F5) was removed from the
benchmark output.

## RustingStrata first-class provider

`rustingstrata` (alias `strata`) is a local provider beside Ollama,
LM Studio and llama.cpp, defaulting to `http://127.0.0.1:8080/v1`
(`RUSTINGSTRATA_HOST` overrides; `--api-key` on the server maps to the
provider api key). Point it at a server started with, for example:

```bash
rustingstrata serve --ctx 32768 --kv q8 --parallel 2 \
  --cache-ram 4096 --prompt-cache ~/.cache/strata/prompt-cache \
  --preserve-thinking
```

`--ctx` is the real per-slot window KITT budgets against (discovered
from `/props`, never assumed); `--parallel N` gives each slot its own
`--ctx` allocation; `--cache-ram` parks other conversations in host
RAM instead of evicting them; `--prompt-cache` persists the prefix
cache across restarts; `--preserve-thinking` is the server default
and matches what KITT now sends on the wire (below).

How it differs from the other local backends:

- Discovery is `GET /props` + `GET /v1/models`. The `/props` `n_ctx`
  is the *loaded* model's allocation, so only the loaded descriptor
  (named by `model_alias`, else first in `/v1/models`) is enriched
  with it; other listed models keep their advertised window. Naming
  another known model in a request switches the loaded model, so the
  economic warm checks `/v1/models` first and skips rather than
  switching models, and health uses `GET /health` (no switch risk).
- Action route: native tools only when discovered/configured
  (`tool_choice="required"` does not force a call on this server),
  else JSON Schema first — subset-sanitized to the documented
  keywords (no pattern/length/count/bounds; host validation stays
  authoritative) — with a one-shot GBNF grammar fallback on a 400,
  then the text envelope. Grammar and `response_format` are never
  sent together.
- Think-off on action rounds sends `reasoning_effort="none"` (the
  documented kill switch, priority over `enable_thinking`) plus
  `chat_template_kwargs.enable_thinking=false`.
- No `cache_prompt`/`id_slot`: caching is automatic by prefix/history
  and conversations park server-side, so pinning is keeping the
  history byte-stable. The client never probe-promotes a Strata
  endpoint to llama.cpp even though `/props` has the same shape.
- Ledger consumes `usage.prompt_tokens_details.cached_tokens` and
  top-level `timings` (`cache_n`/`prompt_n`/`prompt_ms`) for real
  charged prefill and calibration; `/tokenize` gives exact counts.

Preserve-thinking decision (measured, mock): KITT history strips
`<think>` before persistence, but the server caches the exact
generated prefix including think blocks, and its template drops them
from later history — stripping on the wire therefore breaks the
common prefix at the first think block and re-prefills the assistant
answer after it. The client now keeps a bounded, process-local,
never-persisted cache of this session's own think blocks (keyed by
session scope + hash of the stripped answer) and reinserts them on
the wire only, with `chat_template_kwargs.preserve_thinking=true`.
Nothing reaches the user, memory, ledger or disk; a restart loses
the cache and pays one full prefill. In the deterministic
`benchmarks/local_turn.py` RustingStrata scenario (regex
pseudo-tokens, comparative only): preserved prefill by round is
150/124/6/124/7 (total 411, i.e. delta-only after round 1) versus
stripped 150/306/6/124/7 (total 593); the restricted packed turn is
5 rounds, 0 malformed frames; two alternating parked conversations
prefill 157/157 then 5 per request with 0 evictions. Gates
`rustingstrata_restricted_malformed_frames` and
`rustingstrata_think_preserved_prefill` pin this. These are mock
numbers — no real Strata server/GPU was available in the validation
environment; live behaviour remains covered by the opt-in
`benchmarks/rustingstrata_e2e.py` harness above.

## CI critical-contracts suite time (2026-12-15)

The `critical contracts` job (20-minute timeout) was cancelled on
PRs #229-#233 without a test failure. Measured cause: five tests reach
the semantic classifier with no local model server running, and the
cloud retry default (10 retries, delays 0.5 s doubling to a 60 s cap,
~243 s total) applied to the loopback Ollama profile, so each test
slept ~4 minutes in retry backoff before the deterministic fallback —
~20 minutes for those five alone, plus the lean step re-running three
of them. The rest of the suite measured 98 s with those tests capped
at 10 s each.

Fixes, with no coverage removed (collected 1382 -> 1389 tests):

- Loopback/local profiles get a bounded retry policy (2 retries,
  250 ms base, 1 s cap, no timeout retries); cloud profiles keep the
  long backoff. The semantic classifier's own client is bounded to
  one short retry regardless of backend, since it has a deterministic
  fallback.
- `HistoryDatabase` caches one file connection per thread instead of
  opening a connection per call: applying
  `PRAGMA synchronous = NORMAL` cost ~1 ms per connection on this
  schema/filesystem, so 10k ledger appends took 16.1 s; with the cache
  the same test takes ~0.9 s. Nested blocks join the outer transaction
  and an inner failure poisons it; `close()` never closes a connection
  another live thread is using.

Result, same command as CI
(`python -u scripts/run_release_critical.py --full`), local:
1375 passed, 12 skipped, 2 environment failures (git-diff sandbox,
VM disk space) in 35.7 s, down from >20 minutes of retry sleep. The
lean step that follows it in the job runs in ~3 s.

## Shell facade live IQ2_XS evaluation (2026-12-15)

Measured against local RustingStrata 1.8.1 serving `Qwen4-35B-A3B-abliterated-UD-IQ2_XS`
(`qwen4`, `--ctx 65536`, `--kv q4`, `think=False`, fresh server restarts per arm):

- **Exact `/tokenize` (`add_special=false`):** `shell_contract()` (v3) = **236 tokens**
  (903 chars, `<= 400` gate; v1 was 199 tokens); `json_native_guidance` = 362;
  `json_structured_guidance` = 411; `json_system_prompt` = 530; `shell_system_prompt` (v3) = 404.
- **Cold -> warm KV prefix reuse:** JSON Req 1 cold `cached_tokens=0` / 1,126 prompt (`13,681.82 ms` prompt)
  -> Req 2 warm `cached_tokens=1,173` / 1,247 prompt (`74` new prefill, `1,293.31 ms`).
  Shell v3 Req 1 cold `cached_tokens=0` / 994 prompt (`6,683.87 ms` prompt)
  -> Req 2–4 warm `cached_tokens=997 -> 1,103 -> 1,177` / `1,080 -> 1,174 -> 1,251` prompt
  (`83 -> 71 -> 74` new prefill, `1,187.66 -> 987.41 -> 1,028.18 ms`),
  identical frozen-prefix SHA-256 across all 4 requests, clean `TurnCompleted` via `final_response`.
- **Controlled A/B (`run_coding_trial`, 4 Python `unittest` fixtures, `max_model_calls_per_turn=6`, unchanged JSON path for Arm A):**
  - **Arm A (`json`):** **4/4 passed**, `9/9` valid reads, `4/4` valid writes, `0` policy violations, `36,766` measured prompt tokens (`28,736` cached), `1,899` completion tokens, `309,893.32 ms`.
  - **Arm B (`shell` v3, post-fix):** **3/4 passed** (`TurnCompleted` in **4/4** trials; `0` `TurnBlocked`; pre-fix v1 was `0/4` `TurnBlocked` loop), `11/11` valid reads, `4/4` valid writes, `0` hallucinations (`0%`), `0` policy violations, `33,004` measured prompt tokens (`27,045` cached), `424` completion tokens (**4.48x fewer**), `80,887.56 ms` (**3.83x faster**). `string_norm` failed `unittest` on an IQ2_XS coding error (`'foo--bar' != 'foo-bar'`).
  - **Arm C (Q4 quant):** `UNOBSERVED` (39 GB model vs 26 GiB RAM host limit).
- **Decision:** Do **not** promote `shell` (JSON remains default; `LearnService` `shell-facade-v3` verdict `REGRESSION` on `validation` `3/4` vs `4/4`, `HarnessEvolutionService` `hint_6692871ca92a4d2ba6f756c1c2616a90` `REGRESSING`). Phase 6 LoRA not triggered (`0% <= 5%`). See `docs/SHELL_FACADE.md`.
# Prefix preservation and cache-control limits

The turn loop keeps completed action messages unchanged until context pressure
or overflow invokes the existing receipt/projection path. This avoids replacing
an action immediately after execution, when it is already part of a provider
request. Retry snapshots copy message dictionaries so later in-place receipt
replacement cannot change a previously captured snapshot. Pressure-driven
compaction and rebudgeting can still rewrite the active projection; this is not
yet an immutable incremental session projection.
When projection must remove messages, it now requires a retained recovery copy
and a summary that fits; failure leaves the original active messages in place.
Recovery copies subject to secret redaction are labelled accordingly. A tool
result with no remaining input budget blocks rather than becoming empty.

The turn's ledger uses estimates calibrated from server-reported usage instead
of calling `/tokenize` for each changing transcript. Direct exact-tokenizer
access remains available for explicit measurements. If cache usage exceeds the
reported prompt size, new prefill is unknown rather than zero.

The live RustingStrata append-only control requires each continuation to report
at least the previous prompt token count less the smaller of 32 tokens or 5%.
This allowance covers possible template framing differences; it is a test
tolerance, not a measurement of actual matching tokens. Missing or inconsistent
usage fails the control. This control does not establish performance gains or
prove that a session protocol exists.

At main `c39e4529fe9f29ffc7db8c1e6d77e53e5266351e`, `benchmarks/token_regression.py --check`
now gates `new_input_tokens <= 30%` of baseline (`17,241 <= 34,275`), cumulative
`input_tokens <= baseline` (`107,070 <= 114,250`), and zero `prefix_divergences` within
a turn, because append-only KV-cache preservation keeps written file payloads in the
reusable prefix. These are host estimates, not measured prefill or KV hits. No live
server comparison was performed for this change.

`benchmarks/token_regression.py` now also reports `reusable_prefix_tokens_per_round`,
`new_input_tokens` (17,241 on the 10-round workload), and `prefix_divergences` via
`first_divergent_message_index`. `benchmarks/kitt_inference_e2e.py` adds `--fixture`
offline verification and explicit `--live` runs (no hardcoded endpoint); real GPU and
LAN multi-host benchmarks remain **NOT MEASURED** until integrated with live servers.

### Compact context tier and plan-to-execution boundary

A compact `tier: "tiny"` or `tier: "small"` can target a model even when its
server advertises a much larger window. The soft 2,500-token allowance covers
supplementary context, not the literal user request or the frozen tool/system
contract. Required host guidance may exceed the soft allowance if it still
fits the actual model window. Named workspace paths and symbols use bounded
exact index evidence before breadth-first retrieval. The immutable prefix's
optional server token count is measured only through a trusted local
`/tokenize` capability; regular requests keep the persistent usage calibration.

The plan/execute boundary compares the first request's frozen contract and
loadout separately from its live messages. An isolated/no-history planner
still uses an isolated session. With an unchanged loadout the frozen bytes
can match; a plan with no tools and an execution with tools must differ.
`ContextEnvelopeSnapshot` records those digests and the stable workspace
guidance/preflight digest, without duplicating prompt text. For intra-turn
diagnostics `tool_loop.dispatch_ready` reports the first changed message index
when TRACE is enabled. Early receipt compaction can intentionally change
already-consumed messages under pressure; it never rewrites the system/tool
prefix.

A deterministic captured-provider Maven fixture
(`python -m pytest -q tests/test_compact_context_profile.py`, Python 3.14.11)
compares a 65,536-window profile with and without the explicit compact tier.
The same one-dispatch workload used **3,660 → 2,754 estimated input tokens**
(24.8% less), preserving the literal task and named Maven evidence. These
are host estimates, not provider TTFT, prefill or cache-hit measurements.

## Small-model autonomy: verified routing and incremental execution

The follow-on KITT Inference integration is evaluated by task completion and
observed cache reuse, not merely output token throughput. See
[adaptive routing evidence](ADAPTIVE_ROUTING_EVIDENCE.md) for the bounded
passive, host-verified route comparison, [incremental repository index](REPOSITORY_INCREMENTAL_INDEX.md)
for the Git-file benchmark and exact change containment, and
[goal rescue qualification](GOAL_RESCUE_EVAL.md) for the second-model advisor
and independently tested recipe path. A repeated successful hypothesis is just
an input to a fresh governed execution, never permission to replay a working
command or a substitute for a fresh validation receipt. Existing models,
provider permissions and execution wallets remain authoritative. Synthetic
measurements do not certify task quality on live tiny models.

### Neuro-symbolic execution and measured qualification

See [deterministic symbol edits](STRUCTURAL_EDITS.md) and [test impact / causal diagnostics](IMPACT_VALIDATION.md) for exact host-owned edits and cheap, scoped validation. A focused test is useful feedback, not permission to skip the existing final verification. The [small-model qualification](SMALL_MODEL_QUALIFICATION.md) extends the live synthetic task panel with repeated paired runs that compare independently verified task completion, full validation wall time, provider requests and complete measured token usage. Hardware telemetry and representative workloads remain necessary to certify real deployment gains.
