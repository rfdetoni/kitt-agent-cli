# KITT Agent CLI plugins

KITT extensions are composed by `ExtensionManager` from three independent mechanisms: Python plugins, lifecycle/interception hooks, and MCP servers. Skills remain a separate knowledge/workflow layer.

## Discovery and precedence

Plugins are discovered in this order:

1. bundled first-party plugins shipped inside `kitt.extensions.builtin_plugins`;
2. global user plugins under `~/.kitt/plugins/<plugin>/plugin.toml`;
3. workspace plugins under `<workspace>/.kitt/plugins/<plugin>/plugin.toml`.

Bundled names are reserved. A global or workspace plugin cannot shadow a bundled plugin, and a workspace plugin cannot shadow a global plugin.

External plugins continue to use API version 1 and require explicit content trust. Trust is workspace-scoped, version-aware, and bound to the SHA-256 digest of the plugin content. A content change invalidates the grant. Bundled plugins are trusted as part of the installed KITT distribution; disable them when they are not desired.

## Bundled catalog

| Plugin | Tool | Default | Purpose |
| --- | --- | --- | --- |
| `kitt-project-intel` | `project_intel` | enabled | Detect languages, frameworks, manifests and build systems. |
| `kitt-test-impact` | `test_impact` | enabled | Rank likely affected tests from changed paths. |
| `kitt-lsp` | `lsp_inspect` | enabled | Discover language servers already available on the host. |
| `kitt-openapi` | `openapi_inspect` | enabled | Inspect local OpenAPI/Swagger contracts. |
| `kitt-migration-guard` | `migration_guard` | enabled | Detect destructive/high-risk migration patterns. |
| `kitt-git-worktree` | `git_worktree` | enabled | Inspect worktrees and produce a governed worktree creation argv. |
| `kitt-quality-report` | `quality_report` | enabled | Build targeted/full deterministic verification plans. |
| `kitt-dependency-audit` | `dependency_audit` | enabled | Inspect dependency manifests and lockfiles. |
| `kitt-ci` | `ci_inspect` | enabled | Inspect CI systems and GitHub Actions references. |
| `kitt-container` | `container_inspect` | enabled | Inspect Docker/Podman/Kubernetes descriptors, discover local runtimes, and produce governed argv plans for Compose/kubectl operations. |
| `kitt-release` | `release_plan` | disabled | Produce semantic version/release plans without mutating files. |
| `kitt-github` | `github_inspect` | disabled | Inspect local GitHub remote/MCP integration state. |
| `kitt-database` | `database_inspect` | disabled | Detect database technologies and migration posture without connecting. |
| `kitt-browser` | `browser_inspect` | disabled | Detect browser automation configuration without launching a browser. |
| `kitt-cloud` | `cloud_inspect` | disabled | Detect Terraform/cloud/Kubernetes signals without credentials or network. |
| `kitt-observability` | `observability_inspect` | disabled | Detect local observability libraries/configuration. |
| `kitt-figma` | `figma_inspect` + `mcp.figma-desktop.*` | disabled | Parse Figma design targets and bridge the official Figma desktop MCP server through KITT policy. |
| `kitt-reverse-engineering` | `mcp.reverse-engineering.binary_inspect`, `mcp.reverse-engineering.evidence_compare`, `mcp.reverse-engineering.evidence_probe_compare`, `mcp.reverse-engineering.evidence_query`, `mcp.reverse-engineering.lab_mission_plan` | disabled | Read-only PE/ELF inspection and deterministic result comparison; no binary execution. |

All bundled handlers are lazy and read-only. They do not open database connections, contact cloud/GitHub services, launch browsers, start LSP processes, modify Git state, or read credentials.

`kitt-container` detects local `docker`, `podman`, `kubectl`, and `helm` executables but never invokes them itself. Supported Compose/Kubernetes actions return a bounded `proposed_argv`; execution goes back through `kitt_runtime process.run`, preserving PolicyEngine classification, explicit approvals, sandboxing, and auditability.

## Why mutating plugins return plans

The plugin API can register model-facing tools. Direct filesystem/process mutations from a plugin would bypass the Agent's canonical `PolicyEngine`, single-use approvals, goal fencing and audit path. First-party plugins therefore follow this rule:

`plugin analysis -> explicit plan/argv -> kitt_runtime -> policy/approval -> mutation`

For example, `git_worktree` returns the proposed `git worktree add ...` argv but does not execute it. `release_plan` computes version changes but does not edit version or lock files.

Network-backed workflows use MCP or another authorized KITT integration instead of embedding credentials in plugin code.

## Figma plugin

`kitt-figma` is an opt-in first-party integration. It registers Figma's official desktop MCP endpoint (`http://127.0.0.1:3845/mcp`) as a plugin-owned runtime MCP server and exposes the resulting MCP tools through the normal KITT ToolRegistry. The helper `figma_inspect` normalizes Figma file/node URLs and can perform a bounded workspace scan for design links.

The plugin makes no direct Figma API calls and does not read Figma credentials. Existing user-configured MCP servers are never overwritten or removed. See [FIGMA.md](FIGMA.md) for setup, hosted-MCP limitations, and security details.

## Managing plugins

Use the CLI:

```bash
kitt plugins list
kitt plugins inspect kitt-project-intel
kitt plugins disable kitt-container
kitt plugins enable kitt-release
kitt plugins reload kitt-project-intel
```

External plugins additionally use:

```bash
kitt plugins trust my-plugin
kitt plugins untrust my-plugin
```

Bundled plugins cannot be independently untrusted because their authority is the installed KITT distribution. They can always be disabled per workspace.

## External plugin structure

A minimal external plugin remains:

```text
my-plugin/
├── plugin.toml
└── plugin.py
```

Example manifest:

```toml
name = "my-plugin"
version = "1.0.0"
api_version = "1"
entrypoint = "plugin:setup"
permissions = ["tools.register"]
trusted_in_process = false
enabled_by_default = true
```

Example entrypoint:

```python
def setup(ctx):
    def inspect(args):
        return {"status": "ok"}

    ctx.tools.register(
        "my_inspect",
        inspect,
        description="Inspect something deterministically.",
        schema={},
    )
```

Executable third-party plugins always use an isolated worker; their manifest
cannot grant in-process execution. KITT requires functional Bubblewrap on
Linux and never falls back to an unconfined plugin process. Approved
workspace and network permissions still apply. Bundled and declarative
plugins are unchanged.

## Capability context

API v1 exposes a restricted `PluginContext` containing identity, manifest, events, hooks, tools, commands, namespaced configuration, logger and the canonical workspace path. The workspace path is context, not an authority grant: isolated worker permissions and the runtime policy boundary remain authoritative for untrusted code.

Supported manifest permissions currently include event/tool/model/context/memory/session/filesystem/network/command/provider/MCP/credential capabilities. Plugins receive only the APIs implemented by the current SDK and should not infer authority from a permission name alone.

## Lifecycle

At runtime:

```text
discover manifests
      |
      v
trust/content verification
      |
      v
immutable snapshot
      |
      v
load entrypoint
      |
      v
register tools/hooks/commands
      |
      v
start
      |
      v
active
      |
      v
stop + unregister-by-owner
```

`ExtensionManager.start()` is transactional. A critical extension startup failure triggers rollback of plugins and MCP connections before startup is reported as failed.

## First-party implementation rules

Bundled plugins must remain dependency-light, bounded and deterministic. New first-party plugins should:

- prefer local parsing over LLM calls;
- bound repository scans and output;
- never return secrets;
- never bypass `kitt_runtime` for mutation;
- avoid network by default;
- keep optional external integrations opt-in;
- return structured evidence that can feed verification/review;
- add tests for discovery, trust, enablement and representative output.

VM autonomy: see [VM_SUPERVISOR.md](VM_SUPERVISOR.md). Guest RE lab: see [VM_AUTONOMY_SECURITY.md](VM_AUTONOMY_SECURITY.md).


## Declarative specialist agent profiles

The new **data-only** profile extension requires `agents.register` permission plus `[agents.<id>]` in a plugin manifest. It **does not execute Python code** and has no new authority; a plugin is only considered after it is enabled and content-hash trusted in this workspace.

Example:
```toml
name = "agent-java"
version = "1.0.0"
api_version = "1"
entrypoint = "declarative"
permissions = ["agents.register"]
trusted_in_process = false

[agents.java]
name = "Java Specialist"
role = "IMPLEMENT"
persona_file = "persona.md"
read_only = false
max_tokens = 4096
timeout_seconds = 120
tags = ["java", "spring", "hibernate"]
output_contract = "agent.evidence.v1"
```

Create safely using `kitt agents create` or `kitt agents create java --role code`, then explicitly grant trust with `kitt plugins trust agent-java`. Edit with `kitt agents edit java --persona "..." ` and grant trust again. Use `kitt agents list|inspect|enable|disable|select`, or `/agent` in the TUI.

Roles map to the canonical DISCOVER/ARCHITECT/IMPLEMENT/VERIFY/REVIEW policies; only IMPLEMENT with explicit `allowed_paths` can edit code. Agents cannot escalate their parent capabilities, tool budgets, workspace isolation or approval permissions. `/agent team` launches investigator and creative in parallel only if the existing child concurrency cap permits; it does not create a new scheduler. `/agent msg` uses the authenticated children.send operation and persisted family messages; workers read bounded pending messages on the next turn boundary.

Specialists may call `kitt_runtime` `children.send` only with inherited `child.message` authority. The host derives the sender from the child identity. Messages queue in the existing scoped family message store and are delivered on the next turn, not as live interruptions.


## Per-specialist LLM policy

Agents may include a declarative model routing policy in their trusted plugin manifest:

```toml
[agents.critic.llm]
mode = "preferred"             # auto | preferred | fixed
primary = "review-proxy"       # Existing .kitt-router.json profile name
fallbacks = ["review-direct", "execute"]
reasoning = "high"             # auto | low | medium | high
temperature = 0.1
max_output_tokens = 8192
require_tools = true
remote_egress = "inherit"      # inherit | deny
```

`kitt agents model critic --mode preferred --primary review-proxy --fallbacks review-direct,execute --reasoning high` saves an atomic workspace override in `.kitt-agent-models.json`. `/agent model critic preferred review-proxy review-direct,execute` does the same from TUI. `kitt agents inspect critic` prints effective preferences.

All profile names refer to existing **TaskRouter** profiles (backends: Ollama, OpenAI-compatible, Anthropic, OpenAI, KITT reverse-proxy etc.). Configure provider endpoints/auth first using the normal Model/Provider manager. Different named profiles may point to different reverse-proxy instances (e.g. localhost:3000 and :3001) with separate child browser sessions. Plugins cannot supply credentials, endpoints or implicit network destinations. `fixed` requires one named profile and forbids fallbacks; `preferred` respects explicit ordered fallbacks; `auto` ranks configured profiles by role keywords and context size. The admission route is persisted in each child record (secret-free), and rehydrated in the worker on both new and approval-resumed tasks. Failover uses ProviderCircuitPool and never replays a stream after visible output. Local-only/offline privacy modes reject remote models and remote fallback, even on subsequent child starts. Only use named fallback profiles that satisfy your data-egress policy.
