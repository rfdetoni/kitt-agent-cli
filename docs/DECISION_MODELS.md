# Bounded decision and adaptive execution (Agent CLI 2.3.0)

The decision model is optional and is not an execution role. Clear requests
are handled by deterministic preparation; sparse/ambiguous requests can use a
distinct configured loopback advisor or KITT Inference subject to privacy policy.
The original user request and host-authorized tools remain authoritative.

Configure via the model picker (Decision and Escalation roles, D toggles off/auto)
or use:

- `/model decision local ollama qwen2.5:0.5b`
- `/model decision local status`
- `/model decision off`, `/model decision auto`
- `/model escalation ollama <available-model>`

`KITT_AGENT_DECISION_MODE=off` overrides workspace configuration. The independent
Reverse Proxy instance command remains unchanged. The runtime does not download
weights. The decision stage uses a strict two-field JSON result, up to 96 output
tokens, think disabled, a 12-second profile timeout and no tools. Provider JSON
schema constraints are requested only when advertised. KITT Inference's existing
cache/session implementation is reused with isolated hashed advisor namespaces;
the response LRU remains local to the runtime, not a new distributed cache API.
A small supervised Naive Bayes scope model is trained in memory from 18 curated
synthetic examples. It abstains on sparse/marginal evidence, only widens retrieval,
and is not a fine-tuned generative model. A due warm-index refresh is coalesced
on the existing background worker during auxiliary inference; cold graph reads
and dirty workspace reconciliation remain on the normal pipeline.

Escalation is opt-in. Route selection considers task features, capability, cost,
historical success and latency. Host completion/stall recovery may switch once,
using the latest host-confirmed history and existing budget, schema, approvals
and policy. No cross-origin remote handoff, unresolved mutation, proxy, goal,
specialist, attachment or incompatible wire format is automatically escalated.
Exact replay of an already successful mutation is blocked before tool dispatch.
No tool is added to the user-facing interface.

## Development, context and delegated validation

Model choice for internal children is resolved on the host when the child is
admitted and retained across retries. The task plan can delegate independent,
bounded work; simple turns do not start extra children or classifier calls just
to choose a model.

| Assigned work | Automatic route |
| --- | --- |
| Locate files or symbols, summarize evidence (`DISCOVER`) | `context-gather`, then the configured developer if eligible |
| Inspect focused test or regression evidence (`VERIFY`) | `validate-diff`, then context, then the developer if eligible |
| Write or edit code (`IMPLEMENT`) | Configured development routes only |
| Design or full review (`ARCHITECT` / `REVIEW`) | Dedicated architecture/review profile, otherwise development |

Use the existing Context and Principal model selectors. The default
`validate-diff` route already points to `context`; a distinct configured profile
can be bound via `.kitt-router.json` routing. Actual route bindings, not profile
name or context-window size, determine the automatic worker selection for
discovery, verification and implementation. Explicit per-agent model settings
still take precedence. The advisor-only Decision model stays separate.

A generic child with a known read-only tool list defaults to discovery. Unclear
or writable tool lists do not. Scoped discovery/verification children skip
auxiliary LLM classification, summarization and architectural analysis. Their
report is evidence, not approval or a passing test: the parent/host still
requires actual registered checks and file digests. Path scopes, parent budget,
concurrency and privacy/endpoint authorization remain in place. Existing
transport restrictions apply, including no implicit failover out of KITT
Inference. If no configured model is eligible, admission fails explicitly.

## Reproducible decision-stage measurement

Run `python -m benchmarks.decision_models` for a synthetic fixture, or start an
operator-owned local inference server and run:

```sh
python -m benchmarks.decision_models --live --provider llamacpp \
  --model qwen2.5-0.5b-instruct-q4_k_m --url http://127.0.0.1:18483/v1 \
  --repeats 2 --output decision-results.json
```

Measurements in [decision_qwen_0_5b.json](../benchmarks/decision_qwen_0_5b.json):
Qwen2.5-0.5B-Instruct GGUF Q4_K_M, llama.cpp b13520, CPU 4 threads, 4096 context;
six distinct synthetic requests repeated twice, same model in both paths.
The benchmark isolates the classification stage, not full coding tasks, and
provider prefix caching may affect latency.

| Metric | Legacy semantic compiler | Compact decision |
|---|---:|---:|
| Model requests | 12 | 4 |
| Provider-reported prompt tokens | 4,582 | 373 |
| Provider-reported completion tokens | 690 | 82 |
| Elapsed time | 9.20 s | 1.39 s |
| Intent label matches | 12/12 | 12/12 |
| Scope label matches | 4/12 | 6/12 |

Server peak RSS across both runs: approximately 678 MiB. Python peak measured
separately via tracemalloc. This tiny sample is not generalizable and scope
matches are not perfect; verify full end-to-end coding quality on project
workloads before relying on the advisor for model selection.

## Security/performance review

- High confidence / high severity: generative and specialist failover formerly
  could include an advisor-only configured profile. Excluded advisor/escalation
  roles from generic fallback pools; explicit routing and privacy still fence
  eligible execution candidates.
- High confidence / high severity: model handoff could otherwise replay an
  already completed write. Handoff retains host receipts and blocks exact
  prior mutation signatures at ToolStarted before dispatch. Pending mutation
  and validation receipts prevent handoff. Tested against repeated write.
- High confidence / medium severity: KITT Inference session lifecycle previously
  closed origin state with each client; use a dedicated bounded advisor registry,
  close its resources on processor disposal and never share executor cursors.
- High confidence / medium severity: explicit context-client injections must
  not trigger hidden advisor requests. Preserve the injected contract unless
  an explicit advisor profile is selected or decisions are turned off.
