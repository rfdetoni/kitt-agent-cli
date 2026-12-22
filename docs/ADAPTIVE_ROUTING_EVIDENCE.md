# Evidence-guided local execution routing

Normal automatic implementation, debugging and refactoring may use rolling
host evidence to choose between the configured execution route and its
**explicit `decision-escalation` candidate**. It never searches for providers,
requests a second opinion, warms a new server, or runs an extra model call to
obtain evidence. Ordinary role assignment, configured escalation, provider
retry rules, permissions, sandbox, budget and privacy checks still apply.

The comparison is restricted to low/medium-risk, non-cross-module coding
work with enough intent confidence and at most 8,192 estimated input tokens.
Both profiles must be local and already eligible on the same configured
endpoint, credentials, protocol and tool wire. Fixed/specialist, planner,
validator, Goal/rescue, attachment, dry-run and no-history turns bypass this
policy. Disabling the decision route bypasses it too.

## What is measured

- A successful terminal turn counts only after an attributable source change
  and a host-observed build/test receipt, not after prose, a claimed test,
  a skipped check or syntax-only verification. A failed terminal turn can
  count the last concrete changed-file diagnostic; unknown failures,
  unavailable infrastructure and cancellations are not model quality labels.
- The producing profile is checked after each completed provider stream.
  A provider substitution, model handoff, interrupted request or intervening
  approval prevents attribution rather than charging the wrong model.
- Latency is the wall time of model streams in verified turns, excluding tool
  execution, human approvals and pre-dispatch context gathering. It is not
  a GPU benchmark or a prediction of network speed.
- The private per-workspace state retains at most 64 opaque task/profile
  buckets, 24 deduplicated samples per bucket and 14 days of history. It stores
  no prompt, paths, output, endpoint text or credentials.

Both models need at least eight recent samples in the **same** intent, risk,
complexity and context-size band. A challenger must show either clear
completion-rate separation or at least 20% and 100 ms lower median model
time without a lower verified completion rate or smaller sample count.
Otherwise the existing configured route wins. This is passive learning:
if only one profile ever handles a cohort there is no evidence-based switch.
Corrupt or unavailable private state also leaves the normal route in place.

## KITT Inference locality

When a pinned Inference session already has an exact append-only cursor, the
adapter records the number of logical messages omitted from the wire. This is
separate from provider-reported physical cached tokens. The client checks the
observed checkpoint fingerprint before reusing a cursor, so replacing weights
under the same model alias does not carry forward the old cursor once the
normal capability refresh observes the change. Generation telemetry does not
extend the age of cached server queue/load observations. No new probe, wire
field, KV transfer, or automatic host failover is introduced by this policy.
