# Parallel goal rescue and offline decision datasets

Enable the existing second-opinion route with
`KITT_GOAL_RESCUE_PROFILE=<configured-advisor>`. Set
`KITT_GOAL_PARALLEL_RESCUE=1` to also allow isolated A/B trials when a supervised
coding contract repeats the same verified failure across turns. Keep normal
workspace permissions and sandboxing enabled. The A/B branch additionally
requires autonomous policy, a live goal lease, a workspace-wide read principal,
and two distinct configured loopback model profiles. It does not approve writes,
change the active model routing, or contact a new provider. If this branch
abstains, the existing second-opinion policy still applies unchanged.

The candidates propose one literal line-block replacement each for a single
explicitly named, tracked, small UTF-8 source file. They cannot choose a command,
test, path, dependency installer, or approval. KITT snapshots at most 2,048
tracked files and 24 MiB, refuses untracked inputs or protected/symlink files,
and reproduces the registered failure offline. It evaluates already-distinct
proposals in separate host Bubblewrap stages. The two tests run concurrently;
the model responses are requested separately through the existing budget and
egress checks. Build commands must be the registered preinstalled gate. Test
gates also require an interpretable runner-native summary showing a nonzero
failing baseline and the same per-suite execution, skip, and deselection counts
after repair. Cargo test summaries are supported; the summary parser also
recognizes direct pytest and unittest gates when registered. Quiet Maven/Gradle
test output and unsupported runners are not accepted as proof.

A successful staged result is only a condition for promotion. The canonical
write path rechecks the original tracked inputs and the goal lease, applies the
exact verified bytes with compare-and-swap and undo journaling, and preserves
existing permissions. The normal contract verification runs again on the live
workspace, including the original registered gate. Counting tests does not prove
their semantic correctness or protect against a malicious repository forging
test output; use trusted tests and review the final diff.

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
