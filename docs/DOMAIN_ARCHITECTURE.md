# K.I.T.T. Domain Architecture

KITT uses domain-driven boundaries where they clarify ownership. It does **not** force DDD patterns into presentation or infrastructure code.

## Ecosystem bounded contexts

| Context | Repository | Owns | Does not own |
| --- | --- | --- | --- |
| Agent Execution | `kitt-agent-cli` | task interpretation, goals, execution orchestration, policy integration, approvals, child coordination, session evidence | shared wire schemas, durable semantic-memory engine, browser provider implementation |
| Shared Contracts | `kitt-protocol` | versioned cross-process/domain contracts and SDKs | orchestration decisions |
| Memory | `kitt-memory` | durable semantic memory, provenance, retrieval, lifecycle and dream persistence | conversation execution state |
| Native Data Plane | `kitt-toolbox` | native repository/code intelligence and acceleration | model/provider policy |
| Resident Assistant | `kitt-assistant` | daemon, remote/control-center runtime and resident lifecycle | Agent task semantics |
| AI/Evaluation Workers | `kitt-ai-workers` | isolated eval/evolution/heavy AI workers | interactive Agent authority |
| Provider Gateway | `kitt-reverse-proxy` | authorized provider/API/web sessions and transport normalization | workspace mutation policy |

The root `rfdetoni/kitt` repository is the composition boundary: main-first installers resolve compatible component revisions; CI records immutable SHAs per run.

## Strategic rules

1. A context owns its data model and lifecycle.
2. Cross-context communication uses a public, versioned contract; shared implementation modules are not a shortcut.
3. The Agent is the authority for whether and when a tool executes against a workspace.
4. Memory owns durable semantic knowledge; the Agent owns conversation/history/evidence.
5. Reverse Proxy owns provider/browser transport; it does not decide repository permissions.
6. Toolbox owns acceleration; Python fallback preserves the same behavior contract.
7. UI is an adapter and cannot become a second application/domain authority.

## Agent layers

`kitt.composition.runtime.KittRuntime` is the manual composition root. CLI and
worker entry points import it directly; `kitt.core.runtime` has been removed.
This makes wiring ownership explicit without a compatibility facade. The turn
processor still depends on concrete infrastructure; moving the composition root
does not establish the complete application/domain boundary by itself.

The context hot path now has an explicit inward boundary. Pure token estimation,
provider/routing contracts, secret classification, protocol decoding and JSON
validation live in `kitt/domain`. Budget projection, envelope lowering, incremental
accounting and durable payload eviction live in `kitt/application`; eviction
depends on the `domain.ports.ArtifactStore` protocol, not its SQLite implementation.
These modules import only stdlib, domain/application modules and the shared
`kitt-protocol` contracts. Architecture tests enforce this boundary recursively.
The former import paths have been removed. The broader turn orchestrator still
requires infrastructure separation; this context boundary is a completed slice.

KITT already has domain concepts under `kitt/domain` such as `WorkspaceIdentity`, `SemanticTask`, constraints, context plans and edit results. New domain behavior should keep those concepts free from prompt-toolkit, provider SDK, SQLite and filesystem details.

A practical dependency direction is:

```text
presentation / CLI / TUI
          |
          v
application orchestration
          |
          v
domain concepts + ports
          ^
          |
infrastructure adapters
(SQLite, filesystem, providers, MCP, browser, native)
```

Python does not need a Java-style package hierarchy for every aggregate. Prefer explicit ports/protocols at real substitution boundaries over abstract base classes with one implementation.

## Aggregates and consistency

Use an aggregate only when KITT needs an explicit transactional consistency boundary. Examples that may justify aggregate-like treatment are a Goal with quality gates, an approval/pending-action lifecycle, or a Task Episode with evidence.

Do not treat every dataclass, provider response or database row as an aggregate.

## Repositories

A domain repository abstraction is appropriate only when domain/application code needs persistence without depending on the storage mechanism. Do not wrap an already-stable service solely to obtain the name "Repository".

## Domain services

Use a domain service when behavior represents domain policy that does not naturally belong to one entity/value object. Provider clients, SQLite helpers, renderers and HTTP gateways are infrastructure services, not domain services.

## Compatibility

Refactoring toward these boundaries must preserve:

- `kitt_runtime` model-facing operation names;
- protocol/schema versions unless intentionally migrated;
- installer/component ownership;
- Python fallback semantics when native acceleration is absent;
- existing CLI/TUI behavior unless the change is explicitly user-facing.

Cross-repository migrations require a compatibility window or a coordinated main-first component promotion after all affected repositories pass their own gates.

## Architecture test principle

Architecture checks should enforce stable, high-value boundaries rather than cosmetic folder names. Existing module-boundary CI prevents Rust/native/daemon/evolution ownership from drifting back into Agent CLI. Add new executable rules only after the intended dependency direction is true in the codebase; never make CI bless an aspirational architecture by adding broad exceptions.

## Gateway lifecycle consistency

Agent owns the execution wallet and processing privacy policy; Protocol owns grant fields and typed context schemas. The Proxy owns one queued transaction for the initial web turn and any authorized repairs, with process-scoped replay protection and per-generation context acknowledgement. Memory owns durable request receipts. A browser session and a local listening address confer no authority to classify upstream computation as local or to create unbudgeted retries.

## Harness context boundary

Harness context uses the existing service/repository boundary:

- `HarnessRepository.active()` and `iter_active()` select ACTIVE entries belonging to
  the requested workspace and conversation, plus entries whose corresponding IDs are
  NULL. An omitted ID grants only NULL-scoped visibility; it never means all
  workspaces or all conversations. Callers needing session entries must supply both
  IDs. This intentionally narrows the former unfiltered behavior.
- `render_harness_prompt()` in `kitt.harness.models` is a pure composition rule.
  It keeps the existing ordered prefix of whole entries and counts headers and
  separators toward `max_chars`. Zero disables harness context; a negative budget
  raises `ValueError`. The budget counts Python string characters, not bytes or
  model tokens. Stored harness text remains untrusted context, not policy authority.
- `HarnessService.prompt()` consumes the repository iterator until the first entry
  that does not fit. The repository context manager owns the SQLite cursor and
  connection, including early exits and decoding failures. There is no database
  access for a zero budget.

The renderer needs no network, filesystem, UI or database. Repository tests use
SQLite to verify actual visibility and cleanup behavior. Python materialization is
limited to the fitting prefix and the first rejected entry; SQLite may still scan
and sort all matching rows. This is not a database query-time or per-row size bound.

### Security and performance review of harness context

| Severity | Confidence | Location | Problem | Impact | Secure fix | Validation |
| --- | --- | --- | --- | --- | --- | --- |
| High | High | `HarnessRepository.active` | Missing IDs previously removed scope predicates | Other sessions/workspaces could enter context or refinement previews | Always apply parameterized workspace and conversation predicates | Scope isolation, foreign IDs, inactive entries and refinement-preview regression tests |
| Medium | High | `HarnessService.prompt` | Separators were omitted from budget accounting | Prompt exceeded the configured character budget | Pure renderer counts the complete output and rejects negative budgets | Unicode, exact-fit, overflow and zero-budget tests |
| Medium | High | `HarnessService.prompt` | All rows were decoded before checking the budget | Python memory and decoding work grew with the complete matching history | Stream entries and close cursor/connection with structured context managers | Lazy-consumption test and real SQLite early-exit/error cleanup tests |

Read-only selection introduces no write transaction, migration or new shared mutable
state. Queries bind IDs as data. The in-memory database's existing lock serializes
access, and file connections retain their existing ownership and cleanup behavior.

## Enforced implementation boundaries

The domain owns the single `WorkspaceIdentity` and file-mutation classification.
Persistence resolves identity through `history.repository`; domain construction
never opens SQLite. Shared tool/runtime/skill result contracts are independent
of executors. Runtime authority metadata is declared in `runtime.operations`,
so provider schema generation cannot import the execution pipeline. Configuration
loading, telemetry construction, sandbox broker transport and remote endpoint
validation have explicit owners rather than reverse imports into their callers.

`tests/test_architecture_boundaries.py` enforces domain import isolation, isolated
contract loading, runtime import acyclicity and shared context/index composition.
The audit, changes, security review, API changes and validation evidence are in
[AGENT_IMPROVEMENTS.md](AGENT_IMPROVEMENTS.md).

Provider DTOs and the model port are domain contracts. HTTP transports live in
`adapters/providers`; CLI, TUI and JSON-RPC live in `interface`; runtime assembly
lives in `composition`. Context projection, budgets, envelopes, token ledgers and
eviction are application code and cannot import infrastructure. AST gates enforce
those completed boundaries. The turn coordinator and remaining concrete
persistence/workspace/execution services still require migration; the presence
of these directories alone does not establish complete architectural separation.

`composition.turn.build_turn_processor` owns standalone turn assembly. The
coordinator receives its router, context/index, registry, memory, skills, editing
helpers and model-client factory explicitly. It does not construct these services
or import their implementations at runtime for annotations. All production and
test construction sites use the composition entry point. Conflicting injected
context engines are rejected before service allocation; standalone assembly uses
the same engine/index as its registry and an in-memory index when persistence is
disabled. Failed assembly closes its own index without closing a borrowed one.
This completes construction ownership, not the migration of the turn orchestration
methods and their remaining concrete infrastructure dependencies.
# Turn projection recovery

The active turn owns retry snapshots and releases them at turn completion. A
budget projection may replace removed messages only after private retention and
budget validation succeed. The retained copy is labelled when secret redaction
prevents exact recovery.

# KITT Inference client boundary

`kitt-inference` separates physical locality (`is_local_profile`, loopback only)
from local-model token budgets (`uses_local_model_budget`). Pure deterministic
host selection lives in `kitt/domain/inference_selection.py`, while TLS/CA trust,
origin-scoped credentials, lazy mDNS discovery (`zeroconf`), and incremental v1
session cursors live in `kitt/adapters/providers/`. See [KITT Inference guide](KITT_INFERENCE.md).
