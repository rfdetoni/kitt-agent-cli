# Evaluate a goal's second opinion

Run the deterministic comparison from the Agent CLI checkout:

```bash
uv run --locked --extra dev pytest -q tests/test_goal_rescue_comparison.py
```

The fixture starts with the same failing arithmetic test in each arm. It uses
the goal scheduler, its SQLite state, cross-turn progress receipts, and
contract acceptance checks. It recreates the scheduler without clearing the
recorded progress. The primary and advisory replies are scripted; the test
command executes only bundled fixture code, not model-generated commands.

- **Control:** without an advisor, repeated identical host failures stop the
  goal as `NO_PROGRESS`.
- **Treatment:** one distinct advisor may select a bounded recovery option.
  It does not change the workspace or mark the goal done. A subsequent
  primary attempt must pass the unchanged test and contract verification.
- **Negative controls:** an unknown option leaves the goal blocked, and a
  primary model's completion claim cannot override a failing independent test.

For a live comparison, use two clean workspaces from the same revision and
the same initial failing test, task, primary model, context and budgets. Keep
the advisor unset in one arm; set `KITT_GOAL_RESCUE_PROFILE` to the exact
secondary profile in the other. Record host-verified completions, primary
and advisory calls, elapsed time, and tokens. Compare separately the runs
that actually reached `NO_PROGRESS`; calling the advisor on a synthetic
prompt alone does not measure goal recovery. The deterministic fixture does
not measure either model's coding quality.

## Verified diagnostic memory

The second opinion is tied to the specific host receipt that triggered
cross-turn no progress. An unrelated read, a replayed receipt, a denied
operation, or a toolchain/sandbox problem is not a reason to consult a
different model. The feature remains opt-in using
`KITT_GOAL_RESCUE_PROFILE`. It uses a single tool-free advisory call with
bounded fixed choices and at most one pinned primary retry.

An opted-in goal can reuse a proven hypothesis for a subsequent stalled
goal in the same workspace. KITT stores at most 24 fixed hypothesis IDs for
seven days. A hint is eligible only when a registered build/test gate failed
inside an observed offline Bubblewrap sandbox and the exact same independent
host gate later passed. The recipe key includes the failure category, exact
gate, bounded project manifests/locks, and observed direct system tool
identities. If a manifest, lock, command, or tool revision changes, KITT
does not reuse the old hint. Container tags, remote workers, and wrappers
without a stable observed identity do not qualify for recipe memory yet.

A memory hit skips only the advisory model call. The primary still has to
do the pending work and pass current host verification, and it does not
inherit approvals. The retry cannot replay a recorded completed mutation
with identical arguments; if the bounded receipt history is not available,
no automatic second-opinion retry is attempted. Neither a model's
completion claim nor a remembered hypothesis can replace a host check.
Recipes contain no commands, prompts, paths, test output, credentials, or
permission grants.
