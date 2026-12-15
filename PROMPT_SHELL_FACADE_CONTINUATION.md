# Continue the KITT shell facade

Continue the existing implementation in `kitt-agent-cli`. Read `AGENTS.md`,
`docs/SHELL_FACADE.md`, `docs/RUNTIME_REFERENCE.md`, `docs/AGENT_ENGINEERING.md`,
`docs/PERFORMANCE.md`, and `docs/HARNESS_EVOLUTION.md` first. Treat the discovery
sections in `docs/SHELL_FACADE.md` as historical where they describe future work;
the current status at the top and code are authoritative. Preserve unrelated work.

## Objective and invariants

Complete the opt-in virtual Unix dialect for the local production model
`Qwen4-35B-A3B-abliterated-UD-IQ2_XS`. JSON remains default. Never execute model
commands in a real shell, dispatch `process.run` or `sandbox.run` from the facade,
add capabilities or policies, or bypass coordinator, capability intersection,
single-use approvals, containment, receipts, ledger or golden replay. Existing
governed internal Git/formatter subprocesses are authorized. Treat grammar as
advisory and all model output as untrusted. One declarative versioned spec must
remain the source for whitelist, grammar, prompt and reference. Generated prompts
must be English. One command per action. Fail closed.

## Implemented and evidence

- `kitt/domain/shell_facade.py` contains the spec, parser, mapper, GBNF, prompt,
  reference and read-only output formatting. It covers `ls`, `cat`, `head`,
  `tail`, literal `grep`, `find`, `sed -n`, `wc -l`, and whole-file heredoc.
- Existing read/list/search owners were extended for bounded semantics. Shell
  output is routed before normal policy and approval checks; typed final answers
  bypass action parsing. Mapped/rejected observations use the existing ledger.
- Opt-in `ModelProfile.wire_format` supports `json` and `shell`; unsupported
  grammar providers fail closed. JSON remains default. HTTP framing is bounded.
- Table-driven, injection, deterministic fuzz, policy, path, symlink, approval,
  grammar, JSON baseline and replay tests exist in `tests/test_shell_*.py`.
  Last full run: 1,538 passed, 8 skipped, 145 subtests; compileall and
  `packaging/verify_cleanroom.py` passed.
- Exact production-tokenizer measurement: JSON guidance 411 tokens, shell 200
  tokens (`/tokenize`, `add_special=false`). Grammar produced a final answer and
  a heredoc in smoke tests. A provider-level prefix probe reported 536/561 cached
  JSON tokens and 218/243 shell tokens; slot erase did not establish a cold shell
  baseline. These are not task-evaluation or promotion results.
- Base GGUF shard SHA-256: `e26fdebdf2c17325c33a98760aabfa2f3f5e4ebcca2097b8b9c89f03ff2e4839`
  and `419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4`.
  Verify the exact files and serving configuration again before future experiments.
- Task Episode `ep_e59a9b95c8b944b69b9cb56abd5a308c` exists in local private
  history; it is not a portable repository artifact. No A/B or LoRA has run.

## Remaining work, in order

1. Review the existing changes for security, concurrency, resource leaks,
   data integrity and performance. Confirm bounded/redacted ledger behavior,
   streamed and nonstreamed typed finals, all heredoc edge cases, and JSON byte
   parity. Verify spec, grammar and generated reference stay synchronized.
   Establish the actual Phase 2/3 acceptance evidence; do not infer a passed gate
   from unit tests alone. Prove real cold/warm prefix reuse with a trustworthy
   reset mechanism, and persist exact calibration appropriately. If reliable
   heredoc grammar or policy parity cannot be proven, keep writes on JSON.
2. Use existing `kitt learn experiment`, coding-trial and intervention-ledger
   infrastructure for controlled A/B, without a new evaluation framework.
   Predefine stop/revert and configurable thresholds before running. Same tasks,
   settings and production IQ2 quant: A JSON, B shell. Optionally C shell with a
   larger quant only if resources permit. Measure evidence-led task success,
   valid reads/writes after at most one correction by arm and quant, policy
   violations, input tokens and latency. One policy violation immediately stops
   and reverts. Promotion requires improved task success, no guardrail regression,
   at least 95% valid reads and 90% writes. Neutral success plus token savings is
   an operator trade-off, not automatic promotion. Never auto-change quant.
   Generic cost-only Learn verdict is insufficient for these gates.
3. Finalize `docs/SHELL_FACADE.md`, `docs/RUNTIME_REFERENCE.md`, `CHANGELOG.md`
   and `docs/PERFORMANCE.md` with measured evidence and the documented opt-in
   switch. Enable shell only for the target tier after promotion gates; retain
   JSON default and avoid changing existing personal configuration silently.
4. Phase 6 is forbidden unless arm B has over 5% flag/command hallucinations
   after one correction, recorded in the intervention ledger. If triggered,
   train a small dialect-only LoRA on the exact production GGUF using Unsloth
   GGUF training, curated successful ledger examples, rank 8–32 and 1–2 epochs.
   Verify all base shard hashes before adapter promotion, export GGUF adapter,
   and use the existing `kitt-ai-workers` repository for the gated nightly job.
   Reapply all A/B gates. Do not train or load adapters otherwise.

Run focused tests first, then `python -m pytest -q`,
`python -m compileall -q kitt tests`, and `python packaging/verify_cleanroom.py`.
Report actual measurements, missing evidence and concrete security findings;
never claim unmeasured performance or a passed gate.
