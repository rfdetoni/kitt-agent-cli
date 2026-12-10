# Performance and benchmark methodology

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
system+schema hash is already stable. Cross-turn schema stability is currently an
expected-failure regression test because the enum depends on the turn's tool plan.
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
cache reuse or actual provider tokenization. Overflow retry remains pending.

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
