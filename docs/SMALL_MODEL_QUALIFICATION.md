# Qualification by verified task completion

`benchmarks/small_model_e2e.py` uses a single explicitly chosen, already-running
loopback model and the ordinary governed Agent turn. In each disposable fixture,
unchanged test code starts red and is verified independently before accepting
completion and again after the turn. Every scenario must also demonstrate a
source change without altered fixture layout; a successful shell exit alone
does not establish progress. The before-final host feedback protocol changed
in this harness revision, so regenerate older baseline receipts.
`--extended` adds exact symbol scope and multi-file dependency fixtures. The
benchmark does not download a model, turn on network access, issue extra
provider retries, or weaken OS isolation. It requires a functional strong
sandbox; a stub or unavailable backend is not a live qualification.

Measure the control and candidate with the **same** checkpoint bytes, GPU/CPU,
context, external server setup, and cache condition. Specify the operator's
verified SHA-256 of the exact checkpoint (for split models use a documented
ordered-shard digest) and an identical non-secret hardware/settings label.
The identifier is an operator declaration, not remote hardware attestation.
This harness does not reset model or KV cache. For `cold` comparisons, provide
an actually cold/disabled-cache setup for every repetition; otherwise use a
controlled warm setup, or leave `--cache-condition uncontrolled` (no comparative
qualification). The optional one-token background prewarm is deliberately disabled for
qualification, so every generation is accounted for and the declared cache
condition is not modified by an unmetered request. This policy is part of the
trial protocol digest; do not compare with a historical receipt that lacks it.
The report includes the measured call timeline, host action counters, bounded
diagnostic observations, sanitized terminal errors and initial/final validation
status. The call timeline includes adapter response shape, content length,
finish reason when reported, and an ordinal identifying identical responses
within the fixture. It may include a literal preview only for a closed set of
known commands, bundled fixture filenames and short final placeholders (e.g.
`cat`, `cat calc.py`, `summary`). Other command arguments, arbitrary model text,
response hashes, source contents, prompts, credentials, patches and raw stdout
are excluded from the response diagnostics. Source effects report only changed/unchanged/unavailable
for bundled source names. Use an isolated test server, not a production
conversation.

```sh
python benchmarks/small_model_e2e.py --live --model MODEL --extended --repeats 5 \
  --model-sha256 SHA256 --environment-id LAB_CONTEXT_HW --cache-condition warm \
  --output baseline.json
# On the candidate code with the same model and environment:
python benchmarks/small_model_e2e.py --live --model MODEL --extended --repeats 5 \
  --model-sha256 SHA256 --environment-id LAB_CONTEXT_HW --cache-condition warm \
  --output candidate.json
python benchmarks/compare_small_model.py baseline.json candidate.json
```

To diagnose inconsistent output from the same local Inference checkpoint,
run once with `--provider kitt-inference` and once with
`--provider openai-compatible` against the same server, keeping all other
options fixed and recording equivalent cache conditions. Compare the response
shape, repetition ordinal, source effects and completion before performance;
different adapters may intentionally enforce different output constraints.

Use the same qualification harness on the control and candidate (including the same fixture definitions and instrumented timing), not a historical receipt from the older schema.

The comparison requires equal scenario/repetition, fixture and actual task/host-check protocol digests,
controlled cache labels, checkpoint and environment. It refuses to certify
speed if any task lacks a correct independently verified result in a strong
network-isolated sandbox or if provider usage is incomplete. Partial reported
usage remains diagnostic only. `verified_wall_ms` includes the host's final
verification (the older `duration_ms` measures the turn alone). The qualification
checks median wall time, requests, prompt tokens and completion tokens **per
scenario**, so an unrelated fast scenario cannot hide a regression. Default
limit is 10% regression in each measured median; adjust explicitly. This is a
small panel, not a promise of general coding ability or statistically conclusive
GPU throughput. Collect peak VRAM, RAM, TTFT/TPS and hardware temperatures via
separate server-specific telemetry and repeat on representative projects.


The compact local shell route now avoids copyable placeholder commands. If the
model prematurely finishes a requested edit or host verification fails, the
Agent can request a single targeted replacement for one explicitly named,
existing UTF-8 source file (up to 2048 bytes). The model cannot choose the path
or expected hash; the normal governed write broker performs the optimistic
hash check, authorization and content validation. Unchanged, ambiguous,
oversized or invalid replacements do not become successful writes. Other cases
use the ordinary shell loop and existing bounded recovery. This is not a
second executor or a sandbox bypass.

Diagnostic reproduction with the exact pinned Qwen3 0.6B Q4_K_M checkpoint:
the former full prompt emitted the literal placeholder script in 9 tokens
under GBNF, and the same placeholder outside GBNF. The compact prompt reduced
one fixture from 973 to 637 input tokens and produced correct code in a premature
final response. An isolated replacement prompt produced syntactically correct
addition in 27 output tokens on both reference CPU and fast CPU; the integrated
replacement prompt produced the same code with 176 input tokens. Two of five
fixture candidate replacements were semantically correct by inspection;
three were wrong or unchanged and repeated the error after feedback. These
were generation-only probes; none of the generated commands or files was
executed, and no strong-sandbox task completion or RTX GPU parity is claimed.
