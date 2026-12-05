# K.I.T.T. Agent CLI

Versão **0.89.13**. Documentação de instalação, arquitetura, configuração e uso. Consulte o [CHANGELOG.md](CHANGELOG.md) para o histórico de versões e [integrações opcionais](docs/OPTIONAL_AGENT_ECOSYSTEM.md) para ferramentas externas.

## What’s included

- Autonomous agent loop and goal-oriented execution.
- Provider/model routing for local and remote models.
- SQLite/FTS5 repository intelligence and history.
- Compact, policy-governed `kitt_runtime` tool surface.
- Child agents, retained/passivated agents, scoped agent-family messaging and bounded concurrent execution with atomic mutation fencing and fair contention handling.
- Stable per-child reverse-proxy sessions: each child gets its own browser conversation, while a retained child reuses that same session across reassigned tasks.
- Workspace capability policy and single-use approvals.
- MCP servers/tools, plugins, hooks and external integrations.
- Seventeen bundled first-party plugins for project intelligence, testing, LSP discovery, API/migration analysis, worktrees, quality, dependencies, CI, containers, Figma and opt-in integrations.
- Dreaming/memory consolidation and context compaction.
- Stable prompt-prefix layout with dynamic turn context moved behind invariant execution/tool contracts.
- Consumed tool-result receipts reclaim model context without mutating browser-backed conversation identity.
- Token-pressure history compaction and dependency-aware parallel read-only programmatic flows, including bounded `repo.list` directory reads under the existing `repo.read` capability.
- Durable model-input ledger, Task Episodes, evidence states, sparse session projections and deterministic replay fingerprints.
- Bounded read-only `program.execute` plus durable `program.session.*` state for loops/branching without arbitrary code execution or approval bypass.
- Durable schedules/heartbeats that re-enter the existing follow-up queue, plus pre-output provider parking/failover and headless JSON-RPC.
- Harness snapshots/materialization receipts plus evidence-backed intervention tracking for controlled self-improvement.
- Quality gates, evidence-led completion, risk-aware adversarial review and self-evolution integration.
- Portable Python fallback plus optional native Rust acceleration.
- Daemon/remote integration through the separately packaged Assistant runtime.

---

## Quick links

- [Workflow recipes](docs/RECIPES.md): bounded read-only programs and host-approved write reviews.
- [ACP bridge and review workflow](docs/ACP_AND_REVIEW.md): local IDE integration, preview/apply/rewind and browser diagnostics.


- **Optional ecosystem integrations (FreeLLMAPI, Strix, native memory, project advisor):** [guide](docs/OPTIONAL_AGENT_ECOSYSTEM.md)


- **Complete ecosystem installer:** https://github.com/rfdetoni/kitt
- **Linux sandbox / AppArmor tips:** [Diagnosing Bubblewrap `uid_map` errors](docs/BUBBLEWRAP_APPARMOR.md)
- **GHCR packages:** https://github.com/rfdetoni?tab=packages
- **Reverse proxy:** https://github.com/rfdetoni/kitt-reverse-proxy
- **Native engine:** https://github.com/rfdetoni/kitt-toolbox
- **Resident assistant:** https://github.com/rfdetoni/kitt-assistant
- **AI workers & evolution:** https://github.com/rfdetoni/kitt-ai-workers
- **Protocol contracts:** https://github.com/rfdetoni/kitt-protocol
- **Persistent memory:** https://github.com/rfdetoni/kitt-memory
- **Quick start:** [QUICKSTART.md](QUICKSTART.md)
- **Contributing:** [CONTRIBUTING.md](CONTRIBUTING.md)
- **Runtime reference:** [docs/RUNTIME_REFERENCE.md](docs/RUNTIME_REFERENCE.md)
- **Agent engineering architecture:** [docs/AGENT_ENGINEERING.md](docs/AGENT_ENGINEERING.md)
- **Accessibility:** [docs/ACCESSIBILITY.md](docs/ACCESSIBILITY.md)
- **Performance:** [docs/PERFORMANCE.md](docs/PERFORMANCE.md)
- **Domain architecture:** [docs/DOMAIN_ARCHITECTURE.md](docs/DOMAIN_ARCHITECTURE.md)
- **Naming/license notes:** [docs/NAMING_AND_TRADEMARK.md](docs/NAMING_AND_TRADEMARK.md)
- **Figma integration:** [docs/FIGMA.md](docs/FIGMA.md)

---

## Requirements & compatibility

- Python **3.14+**.
- Git for repository workflows.
- Rust/Cargo is optional for standalone Agent execution; the pure-Python backend remains available.
- The complete K.I.T.T. ecosystem installer resolves the native/runtime dependencies automatically.

For the full supported stack, prefer installing through [`rfdetoni/kitt`](https://github.com/rfdetoni/kitt).

---

## Installation

### Linux / macOS

```bash
curl -fsSL https://raw.githubusercontent.com/rfdetoni/kitt-agent-cli/main/install.sh | bash
```

### Windows PowerShell

```powershell
irm https://raw.githubusercontent.com/rfdetoni/kitt-agent-cli/main/install.ps1 | iex
```

The standalone installer composes the Agent with the Assistant runtime and Evolution/Evals packages. If Rust/Cargo is available it can also build the shared native wheel from `kitt-toolbox`; otherwise K.I.T.T. keeps the portable Python backend.

Use `--no-native` / `-NoNative` to explicitly skip native acceleration.

---

## Running the Agent

```bash
kitt
kitt --root /path/to/project
kitt models
kitt sessions
kitt incident --since 30m
kitt learn
kitt learn suggest
kitt learn experiment start context-cache
kitt learn experiment switch context-cache candidate
kitt learn experiment report context-cache
kitt doctor
kitt --help
```

Composed installations also expose companion workflows:

```bash
kitt daemon status
kitt remote status
kitt evolve runs
```


### TUI navigation

The full-screen TUI uses retained `prompt_toolkit` controls and enables application mouse support by default:

- **Mouse wheel** scrolls only the panel under the pointer. Scroll routing is isolated through a central panel registry.
- **F10** or `/mouse` toggles TUI mouse handling for interactive overlays. The main transcript always leaves terminal mouse reporting free for native text selection/copy.
- **Ctrl+P** is the universal discovery path for commands and actions.
- Direct `Ctrl+X` chords are intentionally limited to **Ctrl+X N** (new conversation), **Ctrl+X B** (sidebar) and **Ctrl+X A** (agents).
- **F12** opens the model/provider wizard. Provider selection, endpoint configuration and authentication remain inside the same modal surface.
- Conversation, timeline, diff, agents, autonomy, **KITT Reverse Proxy** and help share one contextual panel; **Left/Right** switches its active tab.

See [docs/TUI_ARCHITECTURE.md](docs/TUI_ARCHITECTURE.md) for implementation boundaries and performance invariants.

### Durable evidence and controlled evolution

KITT persists the exact model request immediately before provider execution in a
local append-only session ledger. Model-visible inputs can therefore be replayed
without relying on transient prompt assembly state. Session projections fold that
event stream into bounded current views and checkpoint sparsely to avoid turning
SQLite into a hot-path query fan-out.

A Task Episode represents one user objective plus its acceptance boundary. It may
span multiple turns when backed by a durable Goal. Evidence is tracked separately
from outcome labels with the states `PRESENT`, `WIRED`, `EXERCISED`,
`OUTCOME_SUPPORTED`, `MISSING`, `UNOBSERVED`, and `NOT_APPLICABLE`.
Missing observation is never silently converted into success or failure.

Harness changes can be frozen as content-addressed snapshots, accompanied by
materialization receipts and compared through an intervention ledger. An
intervention records its baseline, primary metric, guardrail metric, validation
route, comparison window and stop/revert condition. KITT only marks a later result
as outcome-supported when the comparison is explicit and the guardrail did not
regress.

`flow.execute` remains the deterministic DAG fast path. `program.execute`
adds bounded `call`, `set`, `for_each`, `if`, and `return` control over
the same read-only SafeRuntime operations. It never evaluates model-supplied
Python, JavaScript or shell code.

Runtime state is also captured as revisioned presets and privacy-safe component
snapshots. Controlled baseline/candidate experiments reuse the existing
WorkspaceCoordinator worktree isolation, learning capture emits smallest-owner
proposals, Episode efficiency keeps missing telemetry distinct from zero, and
golden replay verifies provider-boundary request stability without calling a
model.

See [docs/HARNESS_EVOLUTION.md](docs/HARNESS_EVOLUTION.md) for the complete
evidence, experiment and controlled-evolution lifecycle.

### Runtime resilience and operations

KITT keeps maintenance work separate from the execution hot path. Prompt
construction also keeps the invariant agent/tool contract at the front of the
provider request; query-specific memory, skills, formatting, harness state,
repository evidence and conversation history are appended afterwards so
provider prefix caches can reuse the stable portion.

After a stateless/local model consumes a sufficiently large host-tool result and
proposes its next action, KITT replaces that old payload with a deterministic
receipt containing provenance, digest and a bounded excerpt. Browser-backed
reverse-proxy histories are left byte-stable to avoid session resets. History
compaction is driven by token pressure against the selected model's real input
budget instead of a fixed message-count threshold.

Read-only `flow.execute` plans form a bounded dependency DAG. Independent steps
run concurrently by default (bounded by `max_parallel`), while references such
as `$step.field` and explicit `depends_on` edges preserve ordering. Intermediate
payloads remain hidden from the model.

Context compaction can use the configured `summarize`/context route when that route
is independent from the execution lane, fits the request, and is not a
browser-backed reverse proxy session. If no suitable maintenance model is
available, compaction stays deterministic.

Provider recovery is replay-aware: rate-limit responses honor `Retry-After`,
transient retries use bounded proportional jitter, and a request is never
automatically replayed after it has already emitted stream output. Direct
OpenAI-compatible, OpenAI Responses, and Anthropic streams also require an
explicit protocol completion signal instead of silently accepting a truncated
connection.

For operator visibility:

```bash
kitt sessions
kitt sessions --all --json
kitt incident --since 30m
kitt incident --since 2h --session <id> --json
```

`kitt sessions` enriches daemon/local sessions with durable turn state,
staleness, last error and token usage. `kitt incident` reconstructs a bounded
timeline from KITT's structured local logs. See
[docs/OPERATIONS.md](docs/OPERATIONS.md) for details.

Completed, failed, cancelled and timed-out child history no longer consumes
the resident-child admission limit; only live/reusable retained state counts
toward that bound.

Child mutations are coordinated at the real side-effect boundary. Path and
symbol leases are acquired atomically after policy/approval checks, overlapping
directory/file writes conflict, waiting writers use a durable FIFO queue, and
active child owners renew their leases while running or waiting for approval.
Structural edits may additionally hold read leases on bounded dependencies.
This complements per-child Git worktrees instead of replacing them.

Dynamic plugin/MCP tools pass a bounded registration contract before becoming
model-visible: names, handler shape, description and JSON schema are validated,
built-in tools cannot be shadowed, and another extension cannot take over an
existing tool name. Mutable GitHub Actions used by install-hygiene are pinned to
immutable revisions as part of the same supply-chain boundary.

### Approval and update lifecycle

- Tool/command approval prompts remain active **without an automatic timeout** until the user explicitly allows, denies, or cancels them.
- An issued grant remains short-lived, action-bound and single-use; removing the waiting timeout does not make grants reusable.
- In `allow-all` / autonomous mode, ordinary commands keep the user's explicit ALLOW decision and use the best available process isolation when a strong OS sandbox is unavailable. Explicitly denied argv, network elevation, control-plane mutation and other critical authority boundaries remain fail-closed.
- Pending tool conversations stay pinned in `kitt-reverse-proxy`, so session idle/LRU eviction cannot discard a conversation while KITT is waiting for the human decision.
- Daemon-backed approvals require `kitt-assistant-runtime >= 0.2.16`; that runtime treats `PENDING` decisions as durable state with no wall-clock expiry and never evicts an active approval to make room for a newer one.
- Standalone install/update scripts stop resident KITT services, including the daemon and known proxy/gateway services, before replacing the runtime.

Inside the TUI, `/reasoning 0-100` and reasoning shortcuts update providers that support API-side reasoning control. `/verify-full` is available from the command palette/menu and toggles the persistent `KITT_AGENT_VERIFY_FULL` runtime flag. When enabled, KITT adds bounded project compile/typecheck/lint/test gates after edits; when disabled, fast structural validation and targeted checks remain active. With `kitt-reverse-proxy`, the Agent keeps a stable conversation/session ID without creating a new browser conversation every turn. For browser-backed WebChat providers, reasoning/thinking remains configured in the authenticated WebChat UI; the legacy `X-Kitt-Reasoning-Effort` header is compatibility-only and is ignored by the reverse proxy.

---

## Docker

Docker is an optional execution mode; native installation remains supported. Every semantic release tag publishes the Agent image to GitHub Container Registry (GHCR) with OCI provenance/SBOM metadata.

Official image:

```text
ghcr.io/rfdetoni/kitt-agent-cli
```

Release tags publish the following aliases:

```text
vMAJOR.MINOR.PATCH
MAJOR.MINOR.PATCH
MAJOR.MINOR
MAJOR
latest
```

`latest` tracks the newest stable release. For reproducible environments, pin the complete `vMAJOR.MINOR.PATCH` tag or an immutable image digest instead.

Pull and run the published image against the current directory:

```bash
docker pull ghcr.io/rfdetoni/kitt-agent-cli:latest

docker run --rm -it \
  -v "$PWD:/workspace" \
  -v kitt-agent-state:/home/kitt/.kitt \
  ghcr.io/rfdetoni/kitt-agent-cli:latest
```

GHCR packages index: https://github.com/rfdetoni?tab=packages

The direct package page is created by GitHub after the image is published for the first time. Until then, use the packages index above and the canonical image name `ghcr.io/rfdetoni/kitt-agent-cli`.

The release image currently targets `linux/amd64`. The image runs as a non-root `kitt` user with UID/GID `1000`.

### Build from source

To build the current checkout locally:

```bash
docker build -t kitt-agent-cli:dev .
docker run --rm -it \
  -v "$PWD:/workspace" \
  -v kitt-agent-state:/home/kitt/.kitt \
  kitt-agent-cli:dev
```

On Linux hosts with different IDs, build with matching values so bind-mounted workspaces remain writable:

```bash
docker build \
  --build-arg KITT_UID="$(id -u)" \
  --build-arg KITT_GID="$(id -g)" \
  -t kitt-agent-cli:dev .
```

The base image intentionally does not contain every project toolchain. For Java, Node, Rust or other project-specific builds, derive a project image with the required SDKs or use the native runtime. Avoid mounting `/var/run/docker.sock`, the host root filesystem or using `--privileged` unless that authority is explicitly required and understood.

For the integrated Agent + reverse-proxy + browser stack, use the root [`rfdetoni/kitt`](https://github.com/rfdetoni/kitt) `compose.yaml`. Services running on the host, such as Ollama or LM Studio, can be addressed through `host.docker.internal` where supported; the root Compose also defines the Linux `host-gateway` mapping for the Agent container.

---

## Architecture

`kitt-agent-cli` owns the **hot-path coding-agent control plane**:

```text
User / TUI
    │
    ▼
Turn Processor
    │
    ├── Context / memory / compaction
    ├── Model & provider routing
    ├── Policy / approvals / quality gates
    ├── Goals / child agents / scheduling
    │
    ▼
kitt_runtime
    │
    ├── repository operations
    ├── process execution
    ├── plugins / MCP / hooks
    └── optional kitt_native acceleration
```

Heavy or independently deployable capabilities are intentionally owned elsewhere:

| Repository | Ownership |
| --- | --- |
| `kitt-toolbox` | Rust `kitt-native-engine`, PyO3 binding and `kitt_native` wheel |
| `kitt-assistant` | resident Rust daemon/control center and `kitt-assistant-runtime` Python package |
| `kitt-ai-workers` | `kitt-evolution`, `kitt-evals` and optional STT/ML workers |
| `kitt-reverse-proxy` | authorized browser/API gateway with isolated child sessions and provider-plugin SDK |
| `kitt-memory` | shared persistent memory engine |
| `kitt-protocol` | cross-component contracts |

These Python distributions compose through the shared `kitt.*` namespace rather than duplicating source.

---

## First-party plugins

KITT ships 17 bundled plugins through the same extension subsystem used by external plugins. Ten read-only/deterministic plugins are enabled by default: project intelligence, test impact, LSP discovery, OpenAPI inspection, migration guard, Git worktree planning, quality reporting, dependency audit, CI inspection and container inspection.

Release, GitHub, database, browser, cloud, observability and Figma plugins are bundled but disabled by default. Enable them per workspace with `kitt plugins enable <name>`. Bundled plugins are trusted as part of the installed KITT distribution, can be disabled, and cannot be shadowed by global/workspace plugins with the same name. Network access, credentials and mutations remain outside these plugin handlers and continue through MCP or the policy-governed runtime.

See [docs/plugins.md](docs/plugins.md) for the full catalog, tool names, trust model and extension authoring guidance.

---

## Native acceleration

`kitt/native/bridge.py` selects the shared `kitt_native` extension when available and otherwise uses the safe Python implementation.

The model-facing contract does not change between backends. Native acceleration is an implementation detail behind the same bounded `kitt_runtime` surface.

Rust implementation and Rust CI belong in `kitt-toolbox`; this repository intentionally does not build Rust crates.

---

## Isolated task workspace

Use `autopilot.transaction.start` from a clean Git checkout to create a
separate task worktree under `.autopilot-tasks/`. Autonomous sandbox commands
run inside that worktree. Run `autopilot.verify` before optional
operator-authorized `autopilot.publish`; publication uses the fingerprinted
task content. `autopilot.transaction.status` checks the task.
`autopilot.transaction.abandon` leaves its files available for audit while
clearing the active task. It does not overwrite the original checkout.
Regular repository mutations are rejected while a transaction is active.
Worktree metadata remains linked to the repository's Git object store.

## GitHub delivery with prior operator authorization

`autopilot.publish` can publish a previously verified workspace to one
specific GitHub repository/branch, but **only** after the operator configures:

- `KITT_AUTOPILOT_PUBLISH_ENABLED=true`
- `KITT_AUTOPILOT_PUBLISH_REPO=owner/repo`
- `KITT_AUTOPILOT_PUBLISH_BRANCH=main` (or the permitted branch)
- `KITT_AUTOPILOT_GITHUB_TOKEN_FILE=/run/secrets/kitt-github-publisher`
  (preferred for containers, mounted by a trusted Compose override), or
  `KITT_AUTOPILOT_GITHUB_TOKEN` for an operator-managed native runtime.

Credentials are used in the trusted Agent process, not supplied to model
commands, Docker workers, or the browser. The publisher reads file changes
from a bounded Git workspace, requires `autopilot.verify` to have passed
**after** the last modification, verifies local and remote HEAD equality, and
updates the preauthorized GitHub ref non-forcibly. Protected branches or
missing credentials fail closed. The model supplies only a commit message;
it cannot select another repo, branch, remote or token.
Only Content-write scoped GitHub permissions are necessary. The token file
must reside outside the model-accessible workspace; do **not** place secrets
in a project `.env`. The publisher is limited to 100 changed files and
64 MiB of source contents per task; ignored builds/caches and sensitive paths
are never published. Workspaces with local unpushed commits require alignment
before this API-based publication workflow.

## Recoverable autonomous task checkpoints

A root autonomous principal can call `autopilot.checkpoint` with
`{"paths":["src","tests"]}`, or omit `paths` for bounded top-level discovery,
before shell-based file mutations. `autopilot.diff` returns current file hashes;
`autopilot.rollback` requires the exact `expected_current` map from diff and
fails closed if concurrent edits make restoration unsafe. These actions reuse
the existing durable ArtifactStore and EventLedger snapshots (directory bounds
are 1,000 entries and 32 MiB).

`autopilot.verify` runs real build/test gates inside strong sandbox isolation:
operator-provided `KITT_AUTOPILOT_VALIDATION` JSON argument arrays or default
Maven, Gradle, npm, Cargo and Pytest commands detected from the project root.
Exit-code failures report diagnostics, not false completion. Network is opt-in
and requires delegated `network.access`.

## Persistent sandbox broker for Compose

In Compose, the Agent connects to a private local Unix-socket broker. Only
this trusted sidecar holds the Docker daemon socket. Reusable workers are
keyed by workspace, toolchain image and permission profile; a private tmpfs
home maintains language caches between commands. Workers cannot reach the
broker socket, Docker socket, or the KITT state directory.

The broker derives the authorized host workspace from its own Docker
`/workspace` bind-mount metadata; no host path needs to be entered manually.
The optional trusted `KITT_BROKER_HOST_WORKSPACE` override must be an absolute,
non-root host path. A missing/unverifiable mount fails closed.
To approve network access once before an autonomous task, the operator sets
`KITT_AUTOPILOT_DELEGATE_NETWORK=true` for the Agent and
`KITT_BROKER_ALLOW_NETWORK=true` for the broker. The former adds
`network.access` only to new unscoped root user contexts; path-scoped child
principals do not gain a grant automatically. This is deliberately opt-in.

Network-enabled workers additionally require operator
`KITT_BROKER_ALLOW_NETWORK=true` and model runtime `network.access`
capability. No host-shell fallback is permitted.

## Autonomous sandbox execution

In an explicitly **autonomous** workspace, `kitt_runtime` provides
`sandbox.run` with `{"argv":["bash","-lc","mkdir -p out && python -m pytest"],"cwd":".","network":false}`.
Commands are not interpreted by the host command allowlist: arbitrary shell,
build, test and file operations are allowed **inside** a proven OS sandbox.
The principal must hold both `process.run` and `repo.write` capabilities.
In autonomous mode, existing `process.run` calls are automatically redirected
through `sandbox.run` when the sandbox and capabilities are available, allowing
unmodified agent prompts to use the contained executor.
Network access additionally requires predelegated `network.access`.

The Docker worker selects an official Java 25/Maven, Gradle/JDK 25, Node 24, or Rust
toolchain image based on the invoked command. Generic Git and inspection commands
continue to use the base image rather than a project-inferred worker. Missing
toolchain images are pulled by the trusted host broker on first use, without
exposing Docker credentials or the socket to the model. `KITT_AUTOPILOT_IMAGE`
explicitly overrides selection. This may download large images; subsequent
invocations reuse local Docker layers. Package-manager caches are ephemeral.

In autonomous sessions, known toolchain commands prefer the pre-provisioned
Docker image even when Bubblewrap is functional, avoiding host-side missing
executables. Generic Git and inspection commands continue using Bubblewrap.
Explicit operator `KITT_AUTOPILOT_IMAGE` also prefers Docker when available.

Execution prefers a functional Bubblewrap installation (>=0.12). If that is
blocked by AppArmor, the trusted host broker can use an already-pulled local
Docker image (`KITT_AUTOPILOT_IMAGE`, default
`ghcr.io/rfdetoni/kitt-agent-cli:latest`). Prepare the image with
`docker pull ghcr.io/rfdetoni/kitt-agent-cli:latest` outside the agent. The
Docker socket and host home are not mounted; guest filesystem is read-only
except for the authorized workspace and private tmpfs. Network defaults to
none; network-capable tasks use Docker bridge egress, so only delegate it to
trusted workspaces. The repository's `.git` remains writable by the task;
use a disposable checkout/worktree for untrusted code.

The autonomous Bubblewrap executor permits Git metadata writes when `.git` is
an actual directory within the authorized workspace, including Git invoked
through a shell script. Nonautonomous processes still receive read-only `.git`.
Linked worktrees referencing metadata outside the workspace do not gain write
access to external Git state.

This operation does **not** bypass host permissions for `process.run`, change
workspace settings, manage Docker infrastructure, modify unrelated directories,
or provide secret credentials. Without an operational strong sandbox it fails
closed. It is an unattended *execution capability*, not proof that tests pass;
run the project's real validation gates before reporting completion.

## Security & autonomy

K.I.T.T. treats tool execution as an authority boundary rather than a convenience API. Core invariants include:

- workspace path containment;
- sanitized subprocess environments;
- single-use approval grants;
- capability intersection for child agents;
- bounded tool output and artifacts;
- secret-aware egress policy;
- fail-closed tool validation;
- explicit mutation/exploration policy;
- model output treated as untrusted input to the runtime.

Autonomy can vary by workspace, but permissions remain explicit and policy-governed.

---

## Configuration

Configuration precedence is:

1. CLI arguments;
2. environment variables;
3. K.I.T.T. Control Center overrides;
4. runtime defaults.

Useful runtime switches include:

```text
KITT_SAFE_RUNTIME
KITT_DAEMON
KITT_DAEMON_AUTO_START
KITT_RETAINED_AGENTS
KITT_SCHEDULER
```

`KITT_AGENT_VERIFY_FULL` is managed persistently from inside KITT (`/verify-full` or the command palette). The environment variable remains a compatibility fallback only until a persisted menu choice exists. Verification uses a trusted global baseline at `~/.kitt/verification/baselines.json` plus optional constrained project overrides in `.kitt/verification.json`; project files can tune known checks and timeouts but cannot inject arbitrary commands.

Daemon/remote switches become active when `kitt-assistant-runtime` is installed.

---

## Performance philosophy

The Agent keeps flexible orchestration in Python and avoids native complexity where it does not materially help. Native code is reserved for deterministic data-plane work where profiling justifies it.

Hot-path design emphasizes:

- bounded repository/process output;
- SQLite/FTS5 local indexing;
- semantic context filtering before model calls;
- context caching and compaction;
- minimal model-facing tool schemas;
- optional native acceleration without mandatory native runtime cost.

---

## Development

Install the development environment and run the Agent-owned validation suite:

```bash
python -m pip install -e '.[dev]'
python -m pytest -q
python packaging/verify_cleanroom.py
```

Rust formatting, Clippy, tests and native wheel builds run in `kitt-toolbox`. Assistant daemon/remote tests run in `kitt-assistant`; Evolution/Evals tests run in `kitt-ai-workers`.

The root `rfdetoni/kitt` integration workflow freezes every component to immutable SHAs and validates the composed shared namespace across repositories.

---

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for environment setup, ownership boundaries, validation gates, clean-room rules and pull-request expectations. Keep the hot path small, observable and deterministic; prefer KISS/DRY/YAGNI over framework accumulation.

---

## K.I.T.T. ecosystem

| Repository | Responsibility |
| --- | --- |
| [`kitt`](https://github.com/rfdetoni/kitt) | installer and ecosystem composition |
| [`kitt-agent-cli`](https://github.com/rfdetoni/kitt-agent-cli) | autonomous agent control plane |
| [`kitt-reverse-proxy`](https://github.com/rfdetoni/kitt-reverse-proxy) | authorized provider gateway |
| [`kitt-protocol`](https://github.com/rfdetoni/kitt-protocol) | shared contracts and SDKs |
| [`kitt-memory`](https://github.com/rfdetoni/kitt-memory) | persistent memory engine |
| [`kitt-toolbox`](https://github.com/rfdetoni/kitt-toolbox) | native data plane |
| [`kitt-ai-workers`](https://github.com/rfdetoni/kitt-ai-workers) | isolated AI/ML workers and evals |
| [`kitt-assistant`](https://github.com/rfdetoni/kitt-assistant) | resident assistant and Control Center |

---

## License

MIT. See [LICENSE](LICENSE).

## Prompt language policy

K.I.T.T.-generated system, developer, orchestration, recovery, retry, tool-protocol, and validation prompts sent to models are authored in English. User-authored requests are preserved verbatim in their original language. Multilingual routing and intent-detection vocabularies remain multilingual because they are classifier data, not model instructions.

Deterministic semantic routing treats imperative workspace conversions and migrations (for example, converting a Gradle backend to Maven) as mutation-capable implementation work, while explanatory `how to` questions remain read-only.




### Mouse-first TUI interactions

Agent CLI 0.72 reimplements the useful interaction ideas from OpenTUI in the existing Python/prompt_toolkit TUI rather than introducing a second renderer. Interactive surfaces register local-cell hit regions during rendering, so mouse input follows the content actually visible after resize and scrolling.

Mouse and keyboard share the same controller actions:

- command-palette rows can be hovered and clicked;
- approval actions can be selected and confirmed with the pointer;
- conversation rows and timeline rows are clickable;
- autonomy policy choices are clickable;
- model and provider lists retain their existing hover/click behavior;
- KITT Reverse Proxy service, plugin, profile and action controls are clickable.

Mouse support remains enabled by default for interactive overlays. The main transcript does not capture terminal mouse reporting, so native text selection/copy works directly; use `F10` or `/mouse` to disable TUI mouse handling inside overlays as well. Wheel routing remains isolated to the active interactive panel.

Agent CLI **0.72.3** hardens this path: mouse-down records the semantic target without virtualizing the list before mouse-up, plain-text modal scrolling no longer snaps back to row zero, modal projections strip raw ANSI escape sequences before prompt_toolkit renders them, and Reverse Proxy action buttons expose explicit hover feedback without moving their hit-test geometry.

The interaction layer is inspired by OpenTUI's rendered-cell hit testing, focus ownership and keyboard/mouse parity, but is an independent KITT implementation with no OpenTUI runtime dependency.

## KITT Reverse Proxy control center

Agent CLI 0.72 integrates the multi-instance control plane from KITT Reverse Proxy 4.2. Open **KITT Reverse Proxy** from `Ctrl+P` or run `/reverse-proxy`.

The panel opens immediately in a loading state and then refreshes active instances, named browser profiles and connection plugins without blocking the visible modal. Common controls:

- `n`: open **Novo serviço**, choose a provider plugin/profile and start the instance from inside the modal with **Enter** or a mouse click on **Iniciar serviço**.
- `p`: manage named browser profiles.
- `u`: start from a custom WebChat URL.
- `c`: bind the selected instance to Context.
- `e`: bind the selected instance to Principal/Code.
- `v`: bind the selected instance to Validation.
- `r` / `x`: restart or stop the selected instance.
- `F5`: refresh the control-plane snapshot.

Example with independent providers:

```text
Context        -> gemini-context -> Gemini Web  -> http://127.0.0.1:3000
Principal/Code -> chatgpt-code   -> ChatGPT Web -> http://127.0.0.1:3001
```

Equivalent commands:

```text
/reverse-proxy profile create context-google gemini
/reverse-proxy profile create coding-openai chatgpt
/reverse-proxy start gemini --profile context-google --id gemini-context --role context
/reverse-proxy start chatgpt --profile coding-openai --id chatgpt-code --role code
```

Role bindings reuse the existing model router and are persisted in `.kitt-router.json`. Agent CLI does not scan OS process tables; lifecycle and provider discovery remain owned by the reverse-proxy control plane.

See `docs/REVERSE_PROXY_CONTROL.md`.

## Windows Oracle via Dockur existente

O KITT pode verificar sob demanda o Windows 11 já instalado em `kitt-re-win11`
por meio de `kitt re oracle doctor --manifest-sha256 SHA_REAL` e
`kitt re status --check-oracle --manifest-sha256 SHA_REAL`. O operador precisa
provisionar o SSH com comando forçado e um manifesto imutável no guest; o
estado do Docker não autoriza testes automaticamente. Leia
[Windows Oracle Dockur](docs/WINDOWS_ORACLE_DOCKUR.md).

## Docker / Podman QEMU and prebuilt Linux RE toolbox

Optional VM containers can run a user-provided Windows/Linux ISO or QCOW2 through
QEMU plus localhost noVNC, without modifying regular `kitt` coding-agent
execution. Prebuilt Debian RE toolbox tiers (`base`, `wine`, `full`) include
GDB/LLDB, Wine/MinGW, and (full) pinned Ghidra/Frida plus REA 6.4.0/Node 24.

```sh
kitt vm container build --runtime podman --image qemu
kitt vm create --backend podman --os windows --source ~/ISOs/Windows11.iso --yes
kitt vm container start --profile ~/.local/share/kitt/vm-containers/windows-podman/profile.json --install
```

Read [the Docker/Podman VM guide](docs/VM_DOCKER_PODMAN.md) for image build/pull,
local web viewer, runtime permissions, network limitations and toolbox usage. See also [REA MCP and investigation workflows](docs/REA.md).

## Local knowledge graph (Graphify-inspired)
KITT exposes read-only file-level dependency queries over its existing incremental SQLite index. No second index, Graphify package, network, or LLM required. `kitt graph stats`, `kitt graph query AuthService`, `kitt graph affected auth.py`, `kitt graph path source.py target.py --hops 8`, `kitt graph hubs`, `kitt graph communities`. The `repo.graph` runtime operation and mobile `kitt/graph` ACP extension use the same implementation. Cross-file name-resolution edges are INFERRED; evidence is an indexed reference name/line, not a guarantee of call binding. Graphs are bounded (2,000 files, 10,000 edges and symbols; partial index state surfaced). Communities are weak connected components, not Leiden. Source parsers and refresh remain those of KITT. This independent implementation is inspired by https://github.com/Graphify-Labs/graphify and is not affiliated with Graphify Labs. Semantic multimodal extraction and full upstream parity are not included.

## Economy mode
CLI runtime configuration defaults to `KITT_ECONOMY=1`; set `KITT_ECONOMY=0` to restore the assisted classifier, architect and context summarizer. Economy mode uses the existing deterministic planner, avoids auxiliary model summaries and memory recall in the hot path, limits automatic retrieval to 1,536 estimated tokens, lowers context metadata compactly, and uses the deterministic compactor. Original user requests, explicit files, workspace instructions, selected skills, permissions, tool receipts and history remain supported. For native Responses, real provider token usage (including cache/reasoning where available) is reported rather than guessed. `repo.graph` defaults to eight returned nodes in model requests; direct graph queries use the requested bounded limit. No promise of a fixed token or request reduction: test with representative tasks; weaker models may need assisted mode. Neither provider-side prompt caching nor stateless round replay is guaranteed free.

## Virtual catalog (MCPFS-inspired)
One read-only operation `vfs.catalog {action:list|search|read,prefix?,query?,paths?,limit?,offset?}` provides discovery, exact descriptors and SHA-256 of canonical JSON bodies. Paths include `kitt://tools/builtin/repo.read`, `kitt://tools/mcp/mcp.server.tool`, `kitt://skills/name/SKILL.md`. Metadata and schemas are untrusted. Uses the existing registry as live cache; no duplicate persistence, auto-connect, implicit grant, shell, FUSE or invocation via catalog. `mcp.call` remains the existing supervised invocation and requires a registered MCP name. Economy mode may preselect two relevant schemas (4 KiB total) for turns already authorized for MCP. Mobile `repo.batch_read` groups up to four independent list/read operations sequentially; writes are not allowed. `kitt vfs list`, `kitt vfs search graph`, `kitt vfs read kitt://tools/builtin/repo.graph` inspect local descriptors without starting a runtime. Standalone CLI has no live MCP registry, so registered MCP descriptors are accessible within a running agent through `vfs.catalog`. APK uses the local `kitt/vfs` extension. This is an independent logical catalog inspired by https://github.com/openai/mcpfs, not a mount. Remote resource body caching, remote skills, FUSE and virtio-fs are not included in this release.

## Deferred MCP startup and bounded read caches
Set `KITT_MCP_EAGER=0` to skip connecting configured MCP servers at runtime startup. Existing desktop defaults remain compatible; connect selected trusted servers explicitly through the existing daemon MCP connect command. Android's restricted local runtime never eagerly connects MCP servers. Catalog discovery now follows bounded pagination (16 pages, 2,048 entries). Tool-list change notifications invalidate registered descriptors immediately; reconnecting the selected server refreshes the catalog without an extra handshake when the transport is still live. MCP resource list/body caching is opt-in through the existing client read methods (`use_cache=True`); cache is connection-local, 30-second TTL, 16 bodies/256 KiB total, cleared on disconnect, degraded transport and relevant notifications. No tool invocations or authorization decisions are cached. Managed/global skill parsing uses a 32-entry/1-MiB stat-validated cache; workspace trust is always checked live. CLI budget overrides: KITT_MAX_MODEL_CALLS_PER_TURN, KITT_MAX_INPUT_TOKENS_PER_TURN, KITT_MAX_OUTPUT_TOKENS_PER_TURN, KITT_MAX_TOTAL_TOKENS_PER_TURN, KITT_MAX_TOOL_CALLS_PER_TURN. Resource exposure through VFS, automatic on-demand connection by task, remote skill sync and resumable multi-write approval lifecycle require separate implementation. This batch is staged with CI skipped until consolidation.

### Approval bridge and mobile usage accounting
The ACP approval bridge drains the initial async producer before resuming the exact authorized pending action, preventing its cancellation finalizer from racing the approved write. Verified mobile writes invalidate the repository context index. Terminal local ACP results expose existing execution-budget counters (model calls, input/output/total tokens, tool calls); tokens are provider-observed when available, otherwise estimated. This does not yet resume inference after the approved write or support multiple approvals per original turn. CI deliberately skipped.

### Restricted mobile ACP — live supervised turns
The restricted ACP file runtime keeps the original tool loop, context, request budget and completion guard alive while waiting for an individual write approval. Verified writes rejoin the normal host-result and execution-receipt pipeline; subsequent distinct writes require new decisions. Denied/cancelled decisions stop the turn. The producer remains bounded by the existing concurrency slots. This is an in-process continuation, not durable recovery of the live loop after process death; other CLI approval surfaces retain their legacy behavior. CI intentionally skipped during development.

### Mobile transcript economy
For restricted stateless/local file turns, a bounded per-loop digest index identifies identical successful complete reads after execution. Older consumed receipts may omit redundant excerpts while the newest full host result stays in context. No tool invocation, policy check, grant, mutation or browser-backed history is cached or skipped. Token estimates for ordinary user messages are no longer calculated during artifact discovery, and receipt compaction counts each payload once. Benchmarking and integration validation remain pending.

### Context pressure and selective MCP startup
Restricted mobile stateless turns preserve existing transcript prefixes until estimated usage reaches 75% of the configured input capacity. Consumed tool receipts then compact only if they save tokens, preserving host status and native call/result pairing. Mobile does not persist unnecessary tool-output artifacts that its restricted file profile cannot hydrate. Oversized estimated prompts are blocked rather than silently truncating the original task. OpenAI Chat Completions forwards provider-reported cached-token counts into the existing cache-observation path; no billing discounts or cache hit rates are assumed. No new provider-specific request options are sent.

Set `KITT_MCP_SERVERS=server-a,server-b` to automatically connect only selected enabled, trusted MCP servers at startup. An empty selection connects none; unset preserves legacy eager startup. `KITT_MCP_EAGER=false` still disables startup connections, and restricted mobile cannot enable eager connections. Model discovery still never starts servers. Task-driven lazy connection and end-to-end measurements remain pending.

### Explicit MCP on-demand selection
Run `KITT_MCP_EAGER=false KITT_MCP_ON_DEMAND=github,filesystem kitt` to connect only an explicitly named, enabled, trusted, operator-selected server when a full-workspace USER principal with MCP capability calls `mcp.discover` with its exact server_id. General search remains local, no server fan-out, no model-supplied connection configuration. The existing lifecycle loop, per-server connection lock and catalog are reused. Mobile restricted mode never enables on-demand access. Connections stay open until normal shutdown; automatic idle eviction and implicit relevance-based connection are not implemented. The actual tool invocation retains existing authorization checks.

Remote VFS uses the same explicit on-demand selection and requires a full-workspace USER with MCP capability. Use `vfs.catalog` with `{"action":"list","prefix":"kitt://resources/mcp/github/"}` or `{"action":"list","prefix":"kitt://skills/mcp/github/"}`, then read exact returned paths (maximum four, one server/catalog per batch). Resource URIs remain opaque; the server must advertise the resource, and KITT reuses the existing 30-second bounded cache. A remote SKILL.md is untrusted text only; no executable skill activation, installation, MCP prompt execution or filesystem mount occurs. Restricted mobile mode remains local-only. No runtime or provider validation executed yet.

Use `repo.graph {action:"symbol",query:"QualifiedName",source?:"relative/path",limit?:8}` for exact indexed definitions and lexical incoming references plus references in the selected symbol line range. It queries existing SQLite tables without materializing the whole graph or reading file contents. Ambiguous definitions return candidates instead of inventing a target. Reference evidence remains inferred, and truncation is reported. This is not a semantic call graph.

Restricted Android autonomy supports operator-selected autonomous mode for ordinary workspace file writes. Read-only denies both direct and brokered writes; supervised requires approval; autonomous still uses the existing path, capability, remembered denial, control-plane, risk and budget checks. Actual writes emit verified workspace receipts with a bounded prior-content classification. No process, network, hidden-path or remote-tool authority is added.

Restricted mobile runtime accepts an immutable host-selected list of packaged read-only plugins. It does not load or persist desktop plugin-enable preferences; selection is validated against manifest source/permissions and existing trust checks, with all other plugins excluded from startup and direct loading. An empty selection loads no plugins. Desktop startup remains unchanged in scope.
