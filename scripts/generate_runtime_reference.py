#!/usr/bin/env python3
from __future__ import annotations

from kitt.runtime.operations import OPERATION_SPECS


HEADER = """# KITT Runtime Operation Reference

This file is generated from the authoritative runtime operation registry.

Regenerate it with:

```bash
python scripts/generate_runtime_reference.py > docs/RUNTIME_REFERENCE.md
```

The table documents authority metadata. Operation-specific argument validation remains owned by the runtime/handler implementing the operation; callers must use the model-facing tool contract and examples supplied by the Agent.

The model-facing surface is `kitt_runtime`. Its native schema stays fixed while
`runtime.capabilities` discloses at most eight requested operations in live context.
`schema_status=delegate` identifies reused handler metadata; `unavailable` means
that no argument contract is published. Capability presence is informational and
does not bypass policy, path scope, approvals or sandbox checks. Full argument
disclosure for direct handlers remains incomplete.

Large consumed mutation arguments and results become bounded receipts with
artifact recovery. Skill bodies are paged through `skill.call` with `mode=read`.
Offline `kitt learn probe MANIFEST --profile NAME` compares two bounded local
trials; `kitt learn undo ID` restores the prior harness revision. Tool-free manifests
use `name`, `task`, `expected`, `candidate`, `recursion_budget: 0`. Coding manifests
replace `expected` with `fixture`, a map of 2..16 relative Python paths to file
contents (32KB total), including `test_*.py` unittest tests that initially fail.
Each arm uses the normal journal and enforced execution budget (six model calls,
eight tool actions, 600 seconds), with local semantic planning in a fresh workspace;
independent before/after unittest runs require a strong OS sandbox, unchanged
tests/layout and equal nonzero test counts. Both arms must pass the same fixture
and use fewer estimated input tokens before a candidate is composed. Retries and
recursive probes are disabled. This is a bounded Python/unittest probe, not a
benchmark of arbitrary project toolchains. Provider/cache timing evidence must
still be measured separately; host token estimates do not prove a latency gain.

| Operation | Capability | Policy action | Sensitive | Risk | Sandbox | Resume tool |
| --- | --- | --- | ---: | ---: | --- | --- |
"""


FOOTER = """
`KITT_HOME=/absolute/private/directory` selects private state for the process,
including provider endpoint trust/cache, workspace persistence, global KITT
skills and plugins. It leaves the OS home and personal configuration unchanged.
Existing explicit path arguments still take precedence. Use a dedicated directory;
the root, home itself and symlink components are rejected. The directory is owned
by the current user and hardened to 0700. This is an operator environment setting,
not a workspace instruction or a sandbox substitute.

Automatic history compaction now folds consumed increments after the existing
compaction prefix. Earlier summary entries remain verbatim until at least two
summaries dominate the eligible raw increment; only then may they form a higher
tier. The first two entries and the recent tail remain protected. If the tail
starts within a turn, that whole turn remains verbatim. A fold still needs at
least 10% token reduction; a lossless mandatory-fact check and the transaction's
active-head check can refuse it.

Each new checkpoint stores structured JSON with exact source entry IDs, types,
turns, payloads and hashes in a private, conversation-scoped artifact. Historical
context exposes its `artifact:<id>` recovery locator for the existing bounded
`artifacts.read` operation. `CompactionService.recover(conversation_id, entry_id)`
returns one source tier without editing the active context view; recursive tiers
retain the lower-tier IDs. Older checkpoints remain readable in their original
text format. Sources are never deleted by a fold.

This independently implemented policy takes conceptual inspiration from
[billion-context](https://github.com/ranxianglei/billion-context). No upstream
code, proxy, dependency or extra persistence layer is included. Its published
cache percentages are not KITT measurements. Tier selection currently uses local
token mass, not a model of provider cache pricing or cache lifetime.

`ModelProfile.wire_format` defaults to `"json"`. Setting `wire_format = "shell"`
on a supported GBNF provider routes model actions through the bounded virtual Unix
dialect (`kitt-shell/v1`) documented in `docs/SHELL_FACADE.md`, retaining identical
`kitt_runtime` capability, policy, approval, containment, and receipt enforcement.
Unsupported providers fail closed. In live `Qwen4-35B-A3B-abliterated-UD-IQ2_XS`
A/B trials (`2026-12-15`), `"json"` remains the promoted default (`4/4` tasks
passed vs `0/4` for `"shell"` due to post-write read loops hitting the 6-call budget).
"""


def render_runtime_reference() -> str:
    rows = []
    for name, spec in sorted(OPERATION_SPECS.items()):
        rows.append(
            "| {name} | {capability} | {policy} | {sensitive} | {risk} | {sandbox} | {resume} |".format(
                name=name,
                capability=spec.required_capability or "-",
                policy=spec.policy_tool_action or "-",
                sensitive="yes" if spec.sensitive else "no",
                risk=spec.risk_cost,
                sandbox=spec.sandbox_profile or "-",
                resume=spec.resume_tool_name or "-",
            )
        )
    return HEADER + "\n".join(rows) + "\n" + FOOTER


def main() -> None:
    print(render_runtime_reference(), end="")


if __name__ == "__main__":
    main()
