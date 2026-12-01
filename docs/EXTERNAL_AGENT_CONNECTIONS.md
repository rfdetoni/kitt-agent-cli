# External agent connections

OpenCode V2 is available as provider/protocol `opencode-agent`. It uses the
official experimental stateless text generation endpoint and the configured
OpenCode server's provider connections, not copied OAuth tokens. It does not
execute agent tools or create an agent session.

Start an authenticated loopback OpenCode V2 server according to its official
documentation (https://opencode.ai/docs/migrate-v1/). Set a strong
`OPENCODE_PASSWORD` on that server and configure the same server password as
`KITT_OPENCODE_SERVER_PASSWORD` in the KITT process, or via the existing
provider credential configuration. This is a local server password, not a
provider OAuth token. The adapter only accepts numeric loopback HTTP origins.

Example model profile (merge with your current router configuration):

```json
{
  "backend": "opencode-agent",
  "protocol": "opencode-agent",
  "model": "provider/model",
  "base_url": "http://127.0.0.1:4096",
  "credential_ref": "env:KITT_OPENCODE_SERVER_PASSWORD",
  "supports_tools": false,
  "supports_json": false
}
```

The adapter attempts model discovery via GET /api/model and uses
POST /api/experimental/generate/text. These V2 routes are experimental; unknown
response shapes are rejected. Output is buffered, not native token streaming.
Role messages are serialized as a text transcript, not native system-role
semantics. Native tools, structured context and multimodal input are rejected.
Upstream generation settings and output token caps are not enforced by the
documented one-shot interface; use only for explicitly selected text tasks.
The normal KITT privacy policy treats the connection as cloud processing even
on loopback. The provider must permit programmatic use of the selected model.
No automatic POST replay is enabled by default. Real account validation is
required before deployment.

Codex, Antigravity, Claude Code, Gemini CLI, Copilot and ACP delegation are
not implemented by this adapter. Full agent execution is a distinct trust
boundary and must not be advertised as raw model inference.


## ChatGPT plan — direct authorization

For eligible open-source/local use, install the optional `chatgpt-plan`
extra and run `python -m kitt.llm.chatgpt_plan_auth login` in the same local
user context as KITT. Authorize the requested plan scope in the browser.
This creates a KITT-owned registration, validates the ID token and renews
its own OAuth credentials. The current implementation supports one local
account, not multi-account selection. Use the same command with `status`
or `logout`. Removing local credentials does not revoke the remote grant;
manage that and plan usage in ChatGPT settings.

Profile: backend and protocol `chatgpt-plan`, base URL
`https://api.openai.com`, model selected from discovery, empty API key,
no credential_ref, supports_tools and supports_json false. Native text SSE
uses the public Responses API, store=false. Preview limits prevent enforcing
temperature or maximum output tokens. Never use Codex auth files as tokens.
See https://developers.openai.com/siwc/token-sharing-open-source and
https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations.
Paid or remotely hosted integrations require separate access authorization.

## Codex CLI — existing login

Install the official CLI and run `codex login`. Explicitly select backend
and protocol `codex-cli`, base URL `http://127.0.0.1` (a placeholder, no HTTP
connection), model `default` or a known model ID, no KITT credential,
supports_tools and supports_json false. The adapter checks ChatGPT login
and starts an ephemeral read-only `codex exec --json` process in a fresh
temporary directory, passing the prompt on stdin. It ignores user config,
disables web search, refuses native tool requests and does not retry.
It returns the completed text rather than pretending CLI events are token
streaming. This is an opt-in agent delegation, not a tool-free sandbox:
Codex can still read files or execute read-only actions under its sandbox.
Rejecting non-text action events is not prevention of those actions.
Do not select for untrusted prompts or sensitive workloads needing
enforced tool isolation. Use direct ChatGPT plan transport instead.
No automatic CLI model entitlement or catalog is claimed.


## Google Vertex AI — direct ADC connection

For a Google Cloud project authorized for inference, install the optional
`vertex-adc` extra, configure ADC with the official Google Cloud CLI
(`gcloud auth application-default login`), and set the local operator
environment variables `KITT_VERTEX_PROJECT` and `KITT_VERTEX_LOCATION`.
Use backend/protocol `google-vertex-adc`, base URL
`https://aiplatform.googleapis.com`, and an entitled model such as
`google/<model-id>`. No KITT API key or credential reference is needed.
This is direct Vertex inference, **not** sharing an Antigravity subscription.
Google Cloud permissions, billing and quotas apply. Text streaming reuses
the existing OpenAI-compatible transport. Model discovery, native tools
and JSON schema are not exposed in this preview. Authentication is owned
by the Google ADC library. Only the fixed official API origin is accepted.
No automatic retry after dispatch is enabled by default.
See https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/start/openai.


## Local ACP delegation

Install and authenticate the official CLI as the same local OS user.
Antigravity uses `agy acp` (interactive login or `agy acp --login`),
Gemini CLI uses `gemini --acp`, Copilot CLI uses `copilot --acp`.
Explicitly enable the permitted IDs in KITT_EXTERNAL_AGENT_DELEGATION:
antigravity-acp, gemini-cli-acp, copilot-acp (comma separated).
Select the same backend and protocol, base URL http://127.0.0.1
(placeholder), model default or an advertised model, no KITT credential.
Fresh temporary workspace, no client tools, permission requests denied,
text updates streamed and session/stop reason checked. Direct child is
terminated on cancellation; two concurrent processes maximum.
This is agent delegation, not raw inference or an OS sandbox. Internal
actions, extensions, host file access and descendants are controlled by
the installed agent, not ACP. Use only trusted, restricted agents and
trusted prompts. New config-option-only ACP servers may require default
model selection. Windows requires native executable. No account tests
yet. See https://antigravity.google/docs/cli/acp and
https://docs.github.com/en/copilot/reference/copilot-cli-reference/acp-server.


Codex CLI also requires explicit operator opt-in: include `codex-cli`
in `KITT_EXTERNAL_AGENT_DELEGATION`. ACP and Codex use a limited
environment; they are still local agents, not OS-level sandboxes.
Session negotiation does not prove authenticated inference.


## Codex App Server and custom ACP

Enable `codex-app-server` in KITT_EXTERNAL_AGENT_DELEGATION and select that
backend/protocol with base URL http://127.0.0.1 and no KITT credential.
Uses Codex-managed ChatGPT login, model/list, ephemeral read-only threads
and incremental agentMessage deltas via documented stdio. Rejects server
requests and observed tool events, without claiming OS tool isolation.
Catalog entries do not prove model entitlement. The earlier codex-cli
transport remains independently selectable; no silent fallback.
For custom-acp, opt in locally and set KITT_CUSTOM_ACP_EXECUTABLE to an
absolute executable path and KITT_CUSTOM_ACP_ARGS to a JSON string array.
Only the local operator environment determines executable and arguments.
Do not expose these settings to remote clients or untrusted workspaces.
Both transports require trusted agents and account-level validation.


### Direct ChatGPT function calls

When the selected model supports them, explicitly set supports_tools=true
on the chatgpt-plan profile. Functions are grouped in the kitt_host
namespace, with one call per response, and validated against the host's
tool definitions before returning the existing KITT tool bridge. KITT
executes approved tools, not Codex. Function history and matching results
are sent on subsequent stateless calls. Text is buffered when tools are
available to avoid mixing a partial action with visible text. This is
not support for hosted tools, tool search, arbitrary JSON schema or
multimodal inputs. Real-account entitlement and protocol tests remain
required.


### Routing and failover

Existing specialist profile routing remains the control plane. Local agent
delegation profiles are excluded from automatic ranking unless explicitly
named as the primary or an allowed fallback. Effective tool capabilities
are checked regardless of profile flags. Once an external connection is
attempted, KITT never retries or switches providers on that failure, even
if no text has arrived; the outcome may already have incurred usage.
For Claude models use the existing anthropic-messages provider with an
authorized Anthropic API key or supported cloud connection. No Claude
subscription OAuth credentials are collected or proxied.


## Local connection management and acceptance checks

The `kitt connections` command provides JSON diagnostics to local operators
and future Rune consumers. `list` is passive (no agent launches or network),
`status PROVIDER` and `models PROVIDER` explicitly probe the configured
connection, and `verify PROVIDER --model MODEL --confirm-usage` sends a
single fixed synthetic prompt which may consume usage. It reports whether
the expected sentinel was returned, not the model response or tokens.
A successful probe or inventory entry alone never implies inference access.
Use `kitt connections login chatgpt-plan` and `logout chatgpt-plan` for the
separate OAuth connection. Vendor logins remain in the vendor application.
Only the local operator should invoke these commands; a remote API must
not expose login or process launch without an authorization boundary.
OpenCode V2's published one-shot endpoint is buffered, not token streaming.
See https://opencode.ai/docs/api and https://opencode.ai/docs/migrate-v1.
