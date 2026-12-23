# KITT Inference Integration Guide & v1 Contract Specification

## Architecture & Domain Boundaries

- **Provider ID**: `kitt-inference` (`KITT Inference`), protocol `kitt-inference` in `kitt/adapters/providers/catalog.py`.
- **Trust & Egress Isolation**:
  - `kitt/domain/local_model.py` separates physical locality (`is_local_profile`, loopback only) from local-model prompt/sampling budgets (`uses_local_model_budget`). LAN servers traverse the network and NEVER inherit loopback privacy or RustingStrata trust.
  - `kitt/adapters/providers/endpoint_security.py` (`inference_endpoint_origin`, `inference_credential_ref`, `ProviderEndpointTrustStore`) normalizes root or `/v1` origins, rejects userinfo/query/fragment/arbitrary paths/redirects, allows HTTP only on literal loopback or RFC 1918 IPv4 addresses, and scopes optional credentials to `auth:kitt-inference-<sha256(origin)>`.
  - `kitt/adapters/providers/failover.py` keys `ProviderCircuitPool` by `(backend, normalized_origin, model)` with injectable monotonic clock and refuses implicit failover from `kitt-inference` to SaaS or other origins.
- **Registry, Discovery & Selection**:
  - `kitt/adapters/providers/inference_registry.py`: atomic, lock-protected config (`inference-servers.json`, 0600, owner/symlink-checked) storing alias, canonical origin, verified `server_id`, origin-bound `credential_ref`, CA path, `auto_allowed`, `allowed_models`, `allowed_workspaces`, `priority`, and limits.
  - `kitt/adapters/providers/inference_discovery.py`: lazy-loaded DNS-SD mDNS (`_kitt-inference._tcp.local.`) using `zeroconf>=0.132.2`.
    - **Dependency justification**: `zeroconf` is pure-Python/cross-platform (Linux/macOS/Windows), requires no system daemon (unlike Avahi/D-Bus), supports IPv4/IPv6, avoids custom raw DNS packet parsing in Python, and is imported lazily inside `discover_kitt_inference_servers()` so CLI startup (`kitt --help`) incurs 0 extra KITT/zeroconf modules and 0 ms startup overhead.
    - Accepts `id` or `uuid` TXT identities and HTTP advertisements only when a permitted literal private IPv4 address is available. Rejects invalid versions or UUIDs, loopback (unless explicitly enabled), and cloud metadata. Distinguishes `boot_id` restarts, IP changes, and `server_id` collisions. Discovery does not grant trust; register an origin before using it.
  - `kitt/domain/inference_selection.py`: deterministic host selection (`RTT + queue + prefill + decode` in seconds), workspace/model/fingerprint/context/capability filtering, active conversation affinity, pinned fail-closed diagnostics, stale/missing telemetry fallback, and local slot reservations.

## CLI & TUI Setup

```bash
kitt inference discover --timeout 4
kitt inference add --name gpu-sala --url https://infer-gpu.lan:8443 --ca-file ./ca-lan.pem --credential-ref gpu-sala --api-key-env KITT_INFER_TOKEN
kitt inference list --json
kitt inference test gpu-sala
kitt inference models gpu-sala
kitt inference use gpu-sala --model qwen4
kitt inference use --auto --model qwen4
kitt inference doctor --probe
kitt inference remove gpu-sala
```

Secrets are accepted via `--api-key-stdin`, `--api-key-env`, or private reference (`--credential-ref`). Secrets are never written into `inference-servers.json`, `.kitt-router.json`, CLI JSON output, or TUI history. Removing a server unlinks trust if unreferenced, closes sessions/pooled sockets, and preserves shared secrets.

For a server without a key, register its literal private IP with `kitt inference add --name gpu-sala --url http://192.168.1.10:8080`. The server must advertise mDNS for discovery; direct registration also works.

In TUI: `/inference [discover|add|test|models|use|auto|enable|disable|remove]`.

## Incremental v1 Network Contract (for future `kitt-protocol` SDK alignment)

No local `kitt-inference` server repo checkout was present during implementation (`kitt-protocol` at `2cb05bb03e54eb2dc5f81bf151edcbd207ff194e`). The adapter implements and tests these endpoints against a controlled HTTP/HTTPS server:

- `GET /health` -> liveness (`200`).
### Allocated context versus model maximum

The server's `/props.context_window` is the actual allocated per-slot window;
model training limits and aggregate settings are not capacity receipts.
Before budgeting each normal Agent execution turn, KITT refreshes this value
for the exact loaded alias of a selected already-trusted literal loopback/private
KITT Inference endpoint. Custom OpenAI-compatible provider names (e.g.
`remoto`) work too if the endpoint returns the KITT Inference v1 contract.
The probe sends only same-origin authenticated metadata requests. It does not
load or switch models, change the inference server allocation, infer capacities
from model names, contact arbitrary public hosts, or mark remote LAN processing
as private loopback. An identified KITT server reporting a different alias or
an unready or invalid allocation cannot expand the budget; the turn is blocked
rather than silently switching models.

New configured profiles default to automatic allocation tracking. For a
manual Agent cap, edit the corresponding profile in `.kitt-router.json`:
```json
{"context_window":4096,"auto_context":false}
```
The effective limit is the smaller of the explicit cap and the actual server
allocation. Without an explicit policy, old generated defaults (4096, 32768
or the previous discovered value) follow the live allocation; other distinct
legacy numeric caps remain fixed. This maximum is a ceiling, not a request to
fill the window: retrieval, output and small-model policies stay bounded.

### Endpoints

- `GET /props` (authenticated) -> `provider: "kitt-inference"`, `api_version: 1`, `server_id` (UUID), `boot_id` (UUID), `loaded_model`, `model_fingerprint`, `context_window`, `session_protocols` (`["incremental_v1", "full_chat"]`), `capabilities`, `session_limits` (`max_body_bytes`, `max_messages`, `max_output_tokens`, `ttl_seconds`, `max_replay_bytes`).
- `GET /v1/models` (authenticated) -> `{data: [{id, loaded, context_window, model_fingerprint, capabilities}]}` (read-only).
- `GET /v1/status` (authenticated) -> `{server_id, boot_id, status, active, capacity, queued, estimated_wait_ms, prefill_tps, decode_tps, sample_age_ms}`.
- `POST /v1/sessions` -> `{"model", "request_id"}` -> `201 {session_id, revision: 0, model_fingerprint, context_window, ttl_seconds}`.
- `POST /v1/sessions/{id}/generate` -> `{"base_revision", "request_id", "append", "generation"}` -> SSE or JSON terminal commit `{session_id, request_id, revision, committed: true, choices, usage, timings}` followed by `data: [DONE]` in SSE.
- `POST /v1/sessions/{id}/cancel` -> `{"request_id"}` -> `202` pending or `200` terminal commit-win.
- `DELETE /v1/sessions/{id}` -> closes owner session (`403` for other principal, `410` expired).
- Conformance vectors verified offline in `tests/test_kitt_inference_contract.py`: **C01–C10**.

The server's `main` at `6d636b497745a107b8279d98f2ed54b8f5b1c894` advertises `kitt-session/1` and `full_chat` when a model is loaded, despite the README describing sessions as experimental. Its session creation returns `id` instead of `session_id` and generation accepts a restricted message and parameter set. The client therefore uses full chat when both are advertised, and does not apply session-only limits to full-chat requests. The vectors above describe the controlled fixture, not verified behavior of the current server. Live inference and two-host connectivity remain unverified.

## Reproducible Two-Host Integration & Acceptance Runbook (R01–R12)

Use controlled server instances with distinct private CAs, ports, and principals (never disrupt an operator's active server):

1. Record server SHA, model GGUF hash, quantization, `context_window`, KV cache type, and `server_id`.
2. Verify **R01–R04**: discover host A (or register direct root and `/v1` URL without mDNS), approve origin + CA, verify `test` (`server_id`, `/props`, `/v1/models`, `/v1/status`), run a disposable workspace edit+test turn proving two-turn delta append and client-only workspace mutation, correlate sanitized `request_id` metrics.
3. Verify **R05–R10**: test wrong CA/SAN (fails TLS, sends 0 bytes of token/prompt), fake mDNS `tls=0`/metadata IP (rejected), `boot_id` restart / 410 expiry, host B idle vs host A queued (new task selects B, active conversation stays on A), SSE drop + single replay with `request_id`, fingerprint mismatch refusal, and isolated/revoked credentials (`401`/`403` fail-closed).
4. Verify **R11–R12**: containerized server with published port (reachable and offline) and CLI startup offline (`kitt --help`, `kitt inference doctor` failing boundedly within timeout).
5. Run live benchmarks only with explicit authorization:
   ```bash
   python3 -m benchmarks.kitt_inference_e2e --live --server gpu-sala --model qwen4 --only coding --context-window 65536 --output "$OUT/coding.json"
   python3 -m benchmarks.kitt_inference_e2e --live --server gpu-sala --model qwen4 --only compaction --context-window 65536 --output "$OUT/compaction.json"
   ```
   Offline fixture smoke: `python3 -m benchmarks.kitt_inference_e2e --fixture --output "$OUT/e2e-fixture.json"`.
