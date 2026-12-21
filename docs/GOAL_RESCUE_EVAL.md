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
