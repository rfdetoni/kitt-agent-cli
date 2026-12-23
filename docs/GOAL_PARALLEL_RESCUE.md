# Selective goal rescue and offline decision datasets

Enable the existing second-opinion route with
`KITT_GOAL_RESCUE_PROFILE=<configured-advisor>`. For a verified repeated coding
failure, the selective branch is automatic when both already configured small
model profiles use trusted literal loopback endpoints. Set
`KITT_GOAL_PARALLEL_RESCUE=0` to keep diagnostic-only second opinions, or
`KITT_GOAL_PARALLEL_RESCUE=1` to explicitly enable the same isolated candidate
trial for other eligible loopback profiles. Keep normal workspace permissions
and sandboxing enabled. Even in explicit mode, the selective branch requires
autonomous policy, a live goal lease, a workspace-wide read principal, and two
distinct configured loopback model profiles. It does not approve writes,
change the active model routing, or contact a new provider. If this branch
abstains before requesting a candidate, the existing single second-opinion
policy can still apply. Once candidate generation has been attempted, the
branch returns a terminal recovery outcome: no additional advisor fallback
or unverified primary retry is scheduled by that branch.

The candidates propose one literal line-block replacement each for a single
explicitly named, tracked, small UTF-8 source file. They cannot choose a command,
test, path, dependency installer, or approval. KITT snapshots at most 2,048
tracked files and 24 MiB, refuses untracked inputs or protected/symlink files,
and reproduces the registered failure offline. It requests one proposal and
evaluates it in a separate private staged tree without Git metadata. A second
configured model is requested only when the first proposal is malformed or its
original offline gate fails. Duplicate failed proposals are not re-tested;
a passing first candidate needs no second call. Both models receive the same
source and diagnostic prefix with only the fixed alternative hypothesis suffix
changed. This enables prefix reuse where supported, without promising KV reuse
between distinct models. The existing budget, authorization and egress checks
remain authoritative. Build commands must be the registered preinstalled gate. Test
gates also require an interpretable runner-native summary showing a nonzero
failing baseline and the same per-suite execution, skip, and deselection counts
after repair. Cargo test summaries are supported; the summary parser also
recognizes direct pytest and unittest gates when registered. Quiet Maven/Gradle
test output and unsupported runners are not accepted as proof.

This deterministic policy is inspired by selective action verification
([SWE-Verifier](https://arxiv.org/abs/2610.30284)) and tool-integrated filtering
([T1](https://arxiv.org/abs/2504.04718)); it does not implement their learned
verifier or claim their performance. It is only activated for a verified stall
with a configured advisor and a fresh registered gate, not every tool action
or the successful/read-only path.

A successful staged result is only a condition for promotion. The canonical
write path rechecks the original tracked inputs and the goal lease, applies the
exact verified bytes with compare-and-swap and undo journaling, and preserves
existing permissions. The normal contract verification runs again on the live
workspace, including the original registered gate. Counting tests does not prove
their semantic correctness or protect against a malicious repository forging
test output; use trusted tests and review the final diff. Recovery receipts
include only aggregate model/gate attempts and elapsed time; the staged source
and proposals are never written into the adaptive history.

Run the regression/A-B fixture:

```sh
python -m pytest -q tests/test_goal_parallel_rescue.py tests/test_harness_adaptive.py
```

The fixture runs the same independent unittest checks with a simulated
Bubblewrap adapter. Compared with the preceding eager two-candidate fixture,
a correct first proposal requires 1 instead of 2 model attempts and 2 instead
of 3 gate runs (including baseline); a failed first proposal can still use both.
This validates control flow and test outcomes, not physical inference speed,
production sandbox availability or model accuracy on arbitrary repositories.

## Export a local LoRA training/evaluation input

```sh
kitt learn export-dataset --root /path/to/workspace --limit 500
```

This explicit command exports private `train.jsonl`, `test.jsonl`, and a manifest
with counts, schema, split rule, and SHA-256 hashes. It takes only completed
current-workspace contract items with recorded strong offline proof, groups the
split by goal (roughly 80/20), and removes cross-split exact projected duplicates.
Individual rows contain a fixed instruction, a small structured input, verified
check kinds and optional recovery labels, and hashed internal provenance. Raw
prompts, files, paths, commands, diffs, logs, account details and credentials are
never included.

For a local SFT/LoRA trainer, use each row's `instruction` and serialized `input`
as the prompt and serialized `output` as the completion. Keep `test.jsonl` out of
training and keep a separate held-out workspace/scenario cohort when comparing
models across projects. This is a routing/recovery **decision** dataset, not a
code-generation corpus. Check counts and label diversity first: a small export
or an empty split is not evidence of learned improvement. Nothing is uploaded,
downloaded, installed, or trained by export, and no model is changed or enabled.
