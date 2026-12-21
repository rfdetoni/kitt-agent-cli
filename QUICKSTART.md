# K.I.T.T. Agent CLI — Quick Start

This guide gets a new user from zero to a validated coding session without requiring knowledge of KITT internals.

Local defaults allow eight model calls, 24 tool calls and $2 per turn. Unknown
context windows fall back to 32,768 tokens; configure the model's actual window.
Skills enter context as metadata; read bodies on demand with `skill.call` and
`mode=read`. Requirements missing from the host hide the affected skill.

## 1. Requirements

- Python 3.14+
- Git
- A model/provider reachable either directly or through KITT Reverse Proxy
- Rust/Cargo 1.90+ and a native build toolchain are required for the standalone installer

For the complete ecosystem, prefer the installer in `rfdetoni/kitt`.

On Ubuntu/Linux, unattended `process.run` requires a **functional Bubblewrap >= 0.12.0**.
If you see `setting up uid map: Permission denied` or a `Strong sandbox profile ...`
error, follow the [Bubblewrap/AppArmor troubleshooting tips](docs/BUBBLEWRAP_APPARMOR.md).
Do not globally disable AppArmor user-namespace restrictions to make the check pass.

## 2. Install

Linux/macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/rfdetoni/kitt-agent-cli/main/install.sh | bash
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/rfdetoni/kitt-agent-cli/main/install.ps1 | iex
```

Install Rust/Cargo 1.90+ before running either installer. The required native Toolbox is built and verified automatically.

## 3. Verify the installation

### Optional: RustingStrata on your LAN

Export `RUSTINGSTRATA_HOST=http://192.168.100.51:8080/v1` (substitute
your own inference address), then select **RustingStrata** and the
actual model ID in **F12 → Models**. This establishes trust for the
exact origin in your user-owned state. A workspace file cannot grant
provider egress. On this binding, edit the relevant profile in
`.kitt-router.json` to add:

```json
{
  "trust_local_network": true,
  "think": false,
  "tier": "small"
}
```

Use `"action_rounds_think_off": true` instead of `"think": false` to
keep reasoning available on non-action calls. Pick `tiny`, `small`, or
`medium` for model capacity, independently of the server's configured
context window; leave the tier unset to retain window-derived defaults.
Apply the same local origin rules to any separate context/decision profiles
you intend to use with private workspace data.

LAN opt-in applies only to literal RFC1918 or allowed link-local addresses
on a supported local protocol. It does not authorize DNS or metadata
endpoints, environment HTTP proxying, redirects, or cloud failover.
Use HTTPS when the LAN is not trusted. Strata discovery uses `/props`
and `/v1/models`; no recognized capability means text framing. A capable
server uses JSON Schema with a single GBNF fallback, and Strata manages
its own cache (no llama.cpp slot fields). `kitt sessions --json` exposes
the latest measured cache counters when the provider returns them;
missing measurements are not assumed to be zero.



```bash
kitt --version
kitt doctor
kitt models
kitt rpc --help
```

The current supported interpreter policy is documented in [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md).

## 4. Open a workspace

```bash
kitt --root /path/to/project
```

Inside the TUI, use `Ctrl+P` to discover actions and `F12` to configure the provider/model.

A useful first read-only request is:

> Inspect this repository, identify the main modules and explain how requests flow from the CLI to the runtime. Do not modify files.

Then try a bounded implementation request such as:

> Add a unit test for the existing validation behavior. Inspect the relevant implementation first, make the smallest change and run the targeted test.

KITT should gather evidence before mutating files and should report the validation it actually executed.

## 5. Reverse Proxy

When using KITT Reverse Proxy, start or select the service from the **KITT Reverse Proxy** contextual panel or configure the provider through the F12 model/provider wizard.

KITT supports assigning different endpoints to Context, Principal/Code and Validation roles. This is useful when one web provider is used for repository/context reasoning and another for code execution.

See [docs/REVERSE_PROXY_CONTROL.md](docs/REVERSE_PROXY_CONTROL.md).

## 6. Approvals and autonomy

KITT keeps filesystem, process, network and control-plane mutations behind runtime policy.

Use the autonomy controls from the TUI or `/autonomy`. Read-only work remains distinct from mutation-capable work. A pending human approval remains actionable until it is decided, cancelled or invalidated by changed mutation preconditions.

Do not interpret an autonomy mode as bypassing the runtime capability/security boundary.

## 7. Validation

For repository changes, ask KITT to run the smallest useful validation first and then broaden only when needed.

For KITT itself:

```bash
python -m pip install -e '.[dev]'
python -m pytest -q
python -m compileall -q kitt tests
python packaging/verify_cleanroom.py
```

To verify native tools against an already resident RustingStrata `qwen4` at
`http://127.0.0.1:8080`, explicitly opt in:

```bash
python benchmarks/rustingstrata_e2e.py --live --only coding --output /tmp/kitt-live.json
python benchmarks/rustingstrata_e2e.py --live --only compaction --context-window 8192 --output /tmp/kitt-compaction.json
```

The harness uses temporary workspace/state directories and the real provider,
policy and tool loop. Coding requires a functional strong sandbox and unchanged
tests to pass independently before and after the edit. The compaction case seeds
consumed history, then checks automatic folding, exact recovery and a continued
model turn. It never starts or reconfigures the server. Client budgets of 8K, 32K
and 64K are separate from the server's actual context capacity. The manual
`rustingstrata-live` workflow runs the same cases on a configured self-hosted runner.

### Single small-model coding benchmark

Run the edit, implementation, and host-validation scenarios against an
already-running OpenAI-compatible server on loopback:

```bash
python benchmarks/small_model_e2e.py --live --model YOUR_LOCAL_MODEL_ID \
  --base-url http://127.0.0.1:8080/v1 --context-window 8192
```

Use the advertised model ID, not a provider or router alias that can substitute
another model. The benchmark pins every KITT client and completion request to
that profile, disables provider failover and client retries, and does not load
a model or alter server settings. Use a functional strong OS sandbox: the
existing coding-trial harness requires failing tests at baseline and runs
unchanged tests independently after the edit.

The JSON report gives completion rate, wire calls (including same-model
protocol negotiation), elapsed time and provider token usage when available.
The validation case also accepts real host test feedback during the turn;
`recovery_observed: false` can mean the first submitted edit already passed.
Use the same model weights, quantization, server settings, client window and
scenarios on both commits when comparing results. This is fixture evidence,
not proof of general capability or of the server's actual model weights.

## 8. Accessibility

- Keyboard navigation is the canonical interaction path.
- `F10` or `/mouse` toggles mouse reporting.
- Set `NO_COLOR=1` for a color-free interface.
- Set `KITT_HIGH_CONTRAST=1` for the high-contrast palette.
- `TERM=dumb` uses plain terminal styling.

See [docs/ACCESSIBILITY.md](docs/ACCESSIBILITY.md).

## 9. Long-running/headless workflows

For automation that needs a structured stdin/stdout boundary:

```bash
kitt rpc --root /path/to/project
```

The RPC process uses the same KittRuntime as the interactive Agent. Durable
heartbeats and schedules re-enter the normal follow-up queue rather than running
a hidden bypass loop. See
[docs/CONTINUOUS_AGENT_RUNTIME.md](docs/CONTINUOUS_AGENT_RUNTIME.md).

## 10. Next reading

- [README.md](README.md) — project overview
- [CONTRIBUTING.md](CONTRIBUTING.md) — contribution workflow
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — Agent architecture
- [docs/DOMAIN_ARCHITECTURE.md](docs/DOMAIN_ARCHITECTURE.md) — ecosystem bounded contexts
- [docs/RUNTIME_REFERENCE.md](docs/RUNTIME_REFERENCE.md) — model-facing runtime operations
- [docs/PERFORMANCE.md](docs/PERFORMANCE.md) — benchmark methodology
