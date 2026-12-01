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
