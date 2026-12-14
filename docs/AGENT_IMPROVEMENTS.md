# Agent architecture and reliability improvements

## Diagnosis and coverage

Target: K.I.T.T. Agent CLI, Python 3.14, stdlib/SQLite and prompt_toolkit.
The existing strategic contract remains `DOMAIN_ARCHITECTURE.md`. This review
covers the import structure of all 500 Python modules, plus risk-based inspection
of runtime composition/shutdown, turn/context processing, policy/approval,
repository indexing, providers, persistence, skill workers and presentation.
This is not a claim that every line was manually audited.

The first full release gate produced 979 passing tests, 14 failures, 8 skips and
142 passing subtests. Static critical lint passed. Several failures came from a
validation interpreter under `/tmp`, which bubblewrap correctly masks; the
remaining run uses a conventional ignored `.venv` in this checkout and installs
the already-declared Protocol and Assistant components from local checkouts.

Confirmed mechanisms to address:

- Duplicate workspace identity types and an identity-to-SQLite dependency cycle.
- Shared tool/runtime result DTOs imported through their concrete executors.
- Application event annotations importing provider/execution implementations.
- Harness refinement writes commit independently, allowing partial apply/rollback.
- A compressed stream read can loop without consuming more input once a short
  buffer exists.
- Runtime flag writers share one temporary filename and lack serialization.
- The diff presentation model executes blocking, unbounded subprocess capture.

## Proposed architecture

Keep existing ownership rather than create a parallel architecture:

- `domain/entities.py`: immutable workspace identity and domain data; no I/O.
- `history/repository.py`: canonical filesystem path resolution and atomic SQLite
  identity persistence.
- `tools/models.py`, `runtime/models.py`: shared result contracts without executor
  dependencies. Application events use domain results and type-only annotations.
- `harness/refiner.py`: validation/orchestration; `harness/repository.py`: explicit
  transaction boundary, including concurrent apply and rollback.
- Existing runtime/security/filesystem/process adapters retain policy authority.
- Presentation receives a diff loader callable and delegates blocking work to a
  worker thread; the existing Git/process adapter owns execution and limits.
- `core/runtime.py`: composition root retains one ContextEngine/RepositoryIndex.

## Tasks and acceptance

1. Consolidate identity and contracts; remove superseded definitions/helpers.
2. Add regression proof for atomic refinement and stale/concurrent changes.
3. Fix compressed reads and concurrent settings writes with bounded cleanup.
4. Isolate presentation I/O using existing adapters, without new dependencies.
5. Review security, resources, input validation, SQL/path boundaries and big-O.
6. Pass focused tests, full release gate, compilation, critical lint and cleanroom;
   document intentional API changes and concrete remaining environment limits.

No caching, queue, plugin framework, remote embedding, new product feature or
cross-repository implementation change is part of this work.

## Implemented responsibilities and execution flow

`KittRuntime.build` still composes the same TurnProcessor, ToolRegistry,
ContextEngine and RepositoryIndex. A regression test checks object identity at
that boundary. No second execution engine, repository index, model parser or
policy pipeline was introduced.

The user input flow remains CLI/TUI -> turn processing -> domain task/context
rules -> policy-governed tools/adapters -> shared execution results -> events/UI.
Provider adapters now consume the independent `runtime.operations` declaration
and shared `llm.tool_messages` serializer, rather than importing an executor for
schema metadata. `ToolResult`, `SafeRuntimeResult` and skill contracts live in
small dependency-free model modules. Event type annotations no longer load
provider clients or filesystem mutation implementations.

The AST dependency comparison found seven cyclic components in the original
500-module graph when local function imports were included. The resulting
509-module graph has none. Both versions had zero eager top-level cycles: this
is a dependency-direction improvement, not a claim that startup previously
failed. The new architecture test includes resolvable absolute/relative imports
and function-local imports, excludes TYPE_CHECKING-only dependencies, and does
not model arbitrary dynamic import strings or external repositories.

Shared ownership was made explicit without adding interfaces with only one
implementation: settings overlay I/O is separate from descriptor generation;
telemetry construction is separate from observers; the sandbox broker client
is separate from its server; remote endpoint validation is shared by worker
control and artifact transport. The diff model accepts a callable, allowing UI
behavior tests without Git, a terminal, network or storage.

## Security, concurrency, performance and integrity review

All findings below were addressed; confidence describes evidence for the
mechanism, not a general guarantee about the application.

| Severity | Confidence | Location | Problem | Impact | Secure Fix | Validation |
| --- | --- | --- | --- | --- | --- | --- |
| High | High | `harness/repository.py:active` | Missing IDs removed visibility predicates | Other workspace/session entries entered context or previews | Always bind both predicates; NULL means unscoped, not every scope | `test_harness_context.py` isolation, inactive-entry, foreign-ID and preview tests |
| High | High | `harness/refiner.py:apply/rollback` | Entry/status/proposal writes committed independently | Failure or competing apply could leave partial state | Bound repository transaction with BEGIN IMMEDIATE; SQLite rollback replaces compensating writes | `test_harness_refinement_atomicity.py` real abort triggers, file/memory databases and concurrent apply |
| High | High | `harness/refiner.py:_normalize/preview` | A create could carry an existing target ID; mutation authority was not rechecked at apply | Unapproved superseding or stale changes | Reject create IDs and duplicate targets; check ownership/current preview inside transaction; refuse stale rollback | Target-smuggling, inherited-global, stale-preview and revision-chain tests |
| Medium | High | `history/repository.py:get_or_create_workspace` | SELECT followed by INSERT raced with other callers | Unique-key errors and inconsistent identity resolution | One parameterized UPSERT returning the existing persisted ID | Eight concurrent resolutions return the same domain identity |
| Medium | High | `domain/entities.py:WorkspaceIdentity` | Two incompatible identity classes and an identity builder that opened SQLite | Divergent type contracts and reversed persistence dependency | One domain value object; resolve explicitly through the existing repository | Domain-type/concurrency tests and architecture import rules |
| High | High | `history/repository.py:resolve_workspace_identity` | Persisted display metadata must not select the execution root | A stale or modified git_root could redirect a refactored resolver | Derive canonical root from the validated input path, preserving the original behavior | Regression test changes git_root in SQLite and verifies that the selected root cannot move |
| Medium | High | `artifacts/remote_cache.py:_VerifiedZstdStream` | A short existing buffer prevented additional fill progress | Larger/mixed reads looped indefinitely | Fill consumes input or drains pending decoder output; verify digest, frame and byte limits | Subprocess-bounded progress test plus truncation/trailing/digest/size rejection tests |
| Medium | High | `settings/runtime_flags.py` | Shared predictable temporary file and truthiness coercion | Writer collisions, symlink overwrite and string `false` enabling a flag | Existing interprocess lock and secure atomic writer; bounded regular-file reads and exact booleans | Concurrent writers, private permissions, hostile temporary symlink and invalid-type tests |
| Medium | High | `skills/subprocess_sandbox.py` | Unlimited readline/queue before size validation, and exit polling before reader completion | Parent memory growth or dropped final result | Bounded lines/queue, EOF handoff, structured error, process reaping and reader cleanup | Oversized worker result, normal completion, timeout and concurrent-worker tests |
| Medium | Medium | `skills/subprocess_sandbox.py`, `skills/sandbox_worker.py` | Python preexec_fn ran after fork in a threaded host | Potential child-start deadlock | Apply the same Unix limits inside the isolated, single-threaded worker | Eight skill executions from four threads under an outer subprocess deadline |
| Medium | High | `skills/sandbox_worker.py:run_process` | Worker RPC used the rejected command field | Authorized process skills failed the host argv-only contract | Emit argv through the same host broker without changing inherited capabilities | Process-RPC contract test checks payload, MODEL origin and inherited capability set |
| High | High | `ui/overlay_models.py`, `integrations/git.py` | Async reload ran blocking unbounded Git; Git could invoke configured diff programs | Frozen event loop, unbounded capture, repository-controlled command execution | Inject loader, run off loop, reuse bounded ProcessRunner/read-only sandbox, disable external diff/textconv/fsmonitor | Responsive-loop test, real Git diff and hostile external-diff configuration |
| Medium | High | `integrations/git.py:read_git_branch_name` | Unbounded metadata read followed HEAD symlinks | Blocking reads or display of unrelated file content | Existing regular-file/no-follow reader with a 4 KiB cap | Valid, oversized and symlinked HEAD tests |
| Medium | High | `security/credentials.py:CredentialRef`, `domain/entities.py:ModelProfile` | Literal credentials appeared in repr | Secret disclosure through diagnostics/object formatting | Redact literal reference and omit credential fields from dataclass repr | Literal credential resolution is preserved while repr/str omit the sentinel |
| Medium | High | `core/event_bus.py` | Injected observer exceptions escaped publish | Optional telemetry prevented application subscribers | Fail-open observation for both sync and async events | Broken observer still delivers both subscriber events |
| Medium | High | `harness/service.py`, `harness/models.py` | Separator characters were not counted and all matching rows were decoded first | Character-budget overflow and excess Python materialization | Pure prefix renderer counts all characters; streamed repository iteration closes on early exit/error | Exact-fit/Unicode/zero/negative budget and real SQLite cleanup tests |
| Low | High | Shared contracts, settings, provider serialization, broker and telemetry composition | Seven cyclic dependency components, including lazy imports | Coupled ownership and fragile reuse/test isolation | Move shared rules/contracts to their responsible modules; remove dead identity helpers and obsolete in-process skill facade | Whole-module AST acyclicity test and isolated contract-import test |

No new write path weakens policy, approvals, path containment or secret handling.
New SQL binds values as parameters. Harness transitions keep validation and writes
under one writer reservation; file flags use the existing cross-process lock.
Resource handling is structured around context managers/finally blocks.

The renderer is linear in the consumed prefix and uses output-budget-sized
Python materialization plus the first rejected row. SQLite can still scan/sort
all visible rows; this is not a database query-time bound or a per-row size cap.
The Zstd decoder emits at most 64 KiB per fill and retains its existing 64 MiB
transfer cap. Worker transport bounds each line and queued messages; Git output
is capped at 256 KiB and a five-second process timeout. No unmeasured caching or
new asynchronous infrastructure was introduced.

A skill timeout does not asynchronously interrupt an already executing host RPC;
that operation retains its own policy/time budget. Killing a worker is not
authority to abandon a host mutation halfway through. No new cancellation model
or background mutation executor was introduced.

## Intentional API changes

- Import `WorkspaceIdentity` from `kitt.domain.entities`. The duplicate
  `kitt.core.workspace_identity` module, its `build/path_hash` helpers and
  `get_or_create_workspace_identity(root)` were removed. Use
  `resolve_workspace_identity(db, root)`; canonical path resolution belongs to
  the history adapter.
- Git reads moved from `kitt.interface.tui.git` to `kitt.integrations.git`.
  `DiffViewerModel` now takes a zero-argument loader callable. The application
  loader resolves the current runtime, so a workspace switch uses the new root.
- Observer construction moved to `kitt.observability.factory`; the package-level
  `build_default_observer` export remains the normal public entry point.
- Canonical result imports are `kitt.tools.models`, `kitt.runtime.models` and
  `kitt.skills.models`. Runtime operation metadata is declared in
  `kitt.runtime.operations`; existing execution facades keep their public results.
- Unused host `SkillExecutionContext`/SAFE_BUILTINS were removed. Skills continue
  through the existing isolated worker and host capability broker. AST validation
  is shared and relative imports are rejected consistently. `ctx.run_process` takes
  an argv list and emits the existing host argv-only contract.
- Use `HarnessRefiner.prepare` before `apply`. The unchecked `propose` helper and
  caller-supplied `after_snapshot` argument were removed. Creates cannot carry
  target IDs; a target cannot appear twice; session creates require a session;
  mutations cannot alter inherited global entries or stale revisions.
- Omitted harness scope IDs now restrict visibility. Negative prompt budgets
  raise ValueError. Runtime flags require booleans, use bounded reads and reject
  unsafe write targets. Credential repr no longer contains literal values.

No database schema, wire version, product command, model-facing operation name,
installer pin, native ownership or external repository implementation changed.
Persisted workspace IDs and creation timestamps survive repeated resolution.
The atomic resolver uses SQLite RETURNING (SQLite 3.35 or newer); the validated
Python 3.14 environment provides SQLite 3.46.1.
The base executor and extended facade retain their existing operation sets;
the metadata declarations are merely independent of concrete execution.

## Verification and requirement trace

The task follows all requested phases: diagnosis, proposed ownership, tasks,
implementation, behavior tests, intentional breaks and reproducible validation.
Each requested refactoring is tied to actual code:

| Requested refactoring | Delivered evidence |
| --- | --- |
| Remove relevant duplication | One identity type/resolver, shared AST validator and tool-message translation |
| Extract side effects | Git adapter, overlay adapter, telemetry factory and explicit repository transactions |
| Separate input/process/output | Refiner normalization/preview, atomic execution and shared results; pure prompt renderer |
| Eliminate circular dependencies | Zero cyclic components in the runtime import graph, guarded by test |
| Reduce coupling | Contract-only imports no longer load executors, providers or presentation |
| Test without UI/network/database where appropriate | Pure/domain/contract tests, injected diff loader; real SQLite only for persistence invariants |
| Standardize errors/results | Canonical result dataclasses, structured worker failures, explicit ValueError/PermissionError validation |
| Keep contracts small | Existing repository operations and one diff-loader callable; no new service framework |
| Remove obsolete code | Duplicate identity module/database builder and unused in-process skill facade/builtins |
| Improve module responsibility | Domain mutation classification, independent operation declarations and shared remote validation |
| Use strategies only with real benefit | Existing handler/adapter patterns retained; no speculative polymorphism added |
| Allow dependency injection | Composition root retained, bound transaction repositories and injectable presentation/observer dependencies |

Two existing lab tests were made hermetic by using their existing isolated
configuration/container fixtures. Their approval/preflight assertions remain;
they no longer depend on the operator having real lab containers running.
New critical tests are included in `scripts/run_release_critical.py`; no test or
validation gate was removed.

Validation uses an isolated Python 3.14.4 environment with SQLite 3.46.1
and the latest resolved declared dependencies (pytest 9.2.0, Ruff 0.17.7).
Protocol is resolved from upstream HEAD; `uv.lock` records the exact resolution
for reproducibility and can be refreshed with `uv lock --upgrade --refresh`.
No extra Python runtime dependency was introduced. Minimum supported versions
remain contracts, not exact freezes or upper caps.

```bash
.venv/bin/python -u scripts/run_release_critical.py --full
.venv/bin/python -m compileall -q kitt tests
.venv/bin/ruff check kitt --select F401,F841,F821,E9,B904,B905,S314 --exclude '**/__init__.py'
.venv/bin/python packaging/verify_cleanroom.py
.venv/bin/python scripts/benchmark_review.py --iterations 50 --file-bytes 1024
sh -n kitt/vm_assets/vm-entrypoint.sh
git diff --check
```

Architecture coverage is structural across this repository plus behavioral
coverage of the changed flows; it is not an exhaustive proof about every possible
runtime execution. External integrations remain opt-in. Real Docker and Ollama integrations were
executed; Debian/QEMU provisioning and model-driven missions are validated
separately. Android and other repositories are outside this change.

### Previous architecture acceptance results

- Serial full release gate: **1,035 passed, 8 skipped, 142 subtests passed** in
  29.41 seconds. The eight skips are explicit external Docker/Podman/QEMU/Ollama
  integration requirements; no gate or assertion was weakened.
- Compilation, all configured critical Ruff rules, formatting of the new/extracted
  modules and focused test files, cleanroom guard, shell syntax and diff whitespace
  checks passed. The Agent ownership path guard also passed.
- Whole-module dependency check: **509 modules, zero runtime cyclic components**
  under the documented AST model. Domain and contract isolation, shared engine/index
  composition, concurrent workspace resolution and canonical-root protection pass.
- The existing review benchmark completed 50 iterations of the 1 KiB
  preview/apply/rewind scenario: p50 1.390 ms, p95 1.414 ms, peak traced allocation
  111,758 bytes. This is a local guard measurement, not a claimed speedup; it excludes
  model/API/SQLite overhead.
- A clean staging wheel was built and inspected: all 509 Python source files are
  present, obsolete identity/UI modules and graph caches are absent. Artifact:
  `/tmp/kitt-agent-improvements-clean-wheel/kitt_agent_cli-0.89.16-py3-none-any.whl`,
  SHA-256 `82067817479455a34e43b9510e31259eb304f6fb5bb71f0bf1d9a16e1535224a`.

Builds and tests were finalized serially: setuptools metadata regeneration can
interfere with installed-version assertions. An initial wheel reused stale
`build/lib` modules from the existing working tree; it was not accepted as proof.
The final wheel was built from a fresh staging copy of `pyproject.toml`, README,
LICENSE and the current `kitt/` tree, excluding generated caches. Existing local
build outputs were preserved. For a release, build from a fresh checkout/staging
area rather than reusing a populated setuptools build directory.

## Dependency and VM completion

- Exact Python/tool pins and upper caps were removed; Actions follow maintained
  release channels. Runtime image allowlists remain host-owned.
- Explicit container builds pull current base images and bypass dependency build
  caches. REA/Frida resolve current packages; Ghidra resolves the official latest
  release and refuses missing/invalid SHA-256 metadata before downloading.
  Archive and metadata downloads have byte/time limits and HTTPS-only redirects.
  Ghidra source URL/digest are recorded inside the image. Existing project data
  should be backed up before an analyzer upgrade.
- SQLite >=3.35 is checked before database/filesystem mutation. The current
  Python-linked 3.46.1 already satisfies this; no system upgrade was necessary.
- VM readiness now requires authenticated read-only `vm.health`, rather than a
  TCP listener. Missions are never retried as probes. SSH ignores ambient config
  and retains strict pinned host-key verification.
- `vm prepare --ollama-model MODEL --gateway-port PORT` optionally configures
  existing router profiles for the explicitly forwarded host Ollama endpoint.
  Model IDs are validated and shell-quoted; endpoint trust is scoped to that
  exact guest URL. No new guest network route or privilege is granted.

### Additional security review

| Severity | Confidence | Location | Problem and impact | Secure fix | Validation |
| --- | --- | --- | --- | --- | --- |
| Medium | High | `vm_supervisor.py` | TCP forwarding can precede SSH readiness, losing the initial mission | Authenticated bounded health probes before one mission request; strict host keys and isolated SSH config | Readiness regression and real QEMU test |
| Medium | High | `vm_debian.py` | Model setup could permit shell injection or trust an unintended endpoint | Bounded model grammar, shlex quoting, fixed forwarded endpoint and explicit gateway validation before mutation | Bootstrap/injection regressions |
| Medium | High | `vm_assets/Dockerfile.re` | Moving downloads could lose integrity checks | Official HTTPS metadata, required digest, bounded transfer, recorded provenance | Container build/smoke validation |
| Low | High | `history/database.py` | Old linked SQLite fails after setup with unclear SQL errors | Minimum version checked before side effects | SQLite requirement tests |

Reproduce optional QEMU coverage (requires QEMU/KVM, cloud-localds, SSH and a
running host Ollama with the named tool-capable model):

```bash
KITT_DEBIAN_IMAGE_SHA512=<verified-official-image-sha512> \
KITT_AGENT_COMMIT_SHA=<resolved-agent-source-sha> \
KITT_QEMU_OLLAMA_MODEL=qwen2.5-coder:3b \
KITT_QEMU_OLLAMA_PORT=11434 \
.venv/bin/python -m pytest -q tests/integration/test_real_debian_qemu.py
```

Per-run source SHA, image checksums, lock resolutions and local image IDs remain
integrity evidence; none prevents an explicit dependency update.

### Current acceptance evidence

- Final isolated release suite with real Docker: **1,044 passed, 4 skipped,
  142 subtests**, 32.40 seconds (`/tmp/kitt-final-release-serial.log`).
- Real Ollama tests run separately: **3 passed**, 10.72 seconds
  (`/tmp/kitt-ollama-serial-final.log`). A concurrent run with the large QEMU
  model timed out during embedding startup; serial execution avoids model/RAM
  contention without changing assertions or provider deadlines.
- Dedicated Dockerfile Ghidra/Frida stages built and passed offline smoke probes:
  Ghidra **12.2**, published SHA-256 verified; Frida **17.31.1**, Tools **14.13.2**.
  This host lacks BuildKit; identical stage text was staged under /tmp to avoid
  the legacy builder unnecessarily building unrelated Wine stages. The REA
  stage also resolved and reported **7.1.0**. No full Wine image rebuild claimed.
- Compilation, critical lint, cleanroom, YAML syntax, diff whitespace,
  `uv lock --check` and isolated `pip check` pass.
- Graphify refreshed for `kitt/`: **7,072 nodes, 16,557 edges, 356 communities**.
  HTML uses community aggregation above 5,000 nodes. Code update used zero model
  tokens; unresolved references and undirected edge collapse remain documented.

The first dynamic Ghidra build exposed a JDK requirement change (12.2 requires
Java 25+, not Debian's Java 21). The dedicated stage now uses current Temurin,
and smoke checks launch headless Ghidra against `/bin/true` with analysis disabled,
not merely `test -x`. Full-suite evidence above precedes that final smoke-command
change; the affected image/VM unit group was rerun (35 passed).

The final clean wheel contains all **509 Python modules**, excludes obsolete
identity/UI modules and graph caches, and was built in isolated staging after
suite completion. Artifact: `/tmp/kitt-final-clean-wheel/kitt_agent_cli-0.89.16-py3-none-any.whl`.
The wheel was rebuilt after the final smoke-command edit; SHA-256 `d86e9db9de28552c06362d5c2d813106c2f6872325f4fadb9ecfa860b4e22b31`.

### Branch handoff

The current Temurin Java 25 / Ghidra 12.2 image passed the actual governed
`_smoke` invocation with network disabled, dropped capabilities, read-only root
and temporary configuration. The smoke runner now sets XDG_CONFIG_HOME under
its private /tmp, matching existing production analyzer execution.

The QEMU autonomous E2E is **not passing yet**. One run reached the real model
but the mission returned BLOCKED; another remained active for over eight minutes
and was stopped without a result. Subsequent attempts failed before provisioning:
one remote connection closed, and one Python download hash differed from the
manifest. A separate `curl` download of the current Debian image completed at
327.8 MiB and matched the current official SHA-512 exactly. This isolates the
remaining download discrepancy to the Python/direct-mirror path or its response,
not to an incorrect current manifest. The verifier correctly rejected both
unverified transfers. Follow-up: reproduce the direct Python download and get
the autonomous mission to a terminal result, then verify persistence after guest
restart. Do not treat this branch as proof that QEMU autonomous E2E passes.

No full Wine image rebuild or Android/device validation was performed. The
Graphify HTML/JSON/report are reviewable artifacts; extraction caches and
machine-specific interpreter/manifest state remain local and ignored.
