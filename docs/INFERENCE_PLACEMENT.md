# Explicit native prefill/target placement

The experimental `kitt inference placement` diagnostic is separate from
automatic inference selection. It talks only to two registered, trusted,
enabled KITT Inference servers with pinned identities, using their
origin-scoped administrator credentials. Use HTTPS on the LAN; loopback
is allowed for same-machine testing. Enable the server's native opt-in
`kitt-state/1` protocol. OECP discovery alone is not sufficient.

Both servers must be on the same model checkpoint and native backend/cache
layout. They cannot be busy, switch models, or have unknown throughput when
the planner elects to transfer; the target validates the complete state again.
The raw slot is the administrator's single warm-prefix slot. Explicit
prefill may replace the prior admin-owned state; do not use this experiment
on a server currently reserved for unrelated work.

## Existing warm prefix

Measure conservative relay goodput and fixed serialization/transport overhead
before placement. The CLI measures actual transfer duration only after an
explicitly approved transfer; it never silently benchmarks the network.
Example (replace the example rates with measurements):

```sh
kitt inference placement gpu-prefill gpu-decode --model MODEL \
  --link-mbps 100 --overhead-ms 20
```

If the returned decision is `transfer`, repeat with `--execute
--prefix-sha256 DIGEST` using the exact digest from the diagnostic. A changed
prefix is refused. On a cache already resident at the source, the decision
compares the estimated replay on the target to both serialized relay legs
including base64 expansion, fixed overhead and a 10% margin. It does not
export when the target is busy, unavailable, or the estimate is unknown or
unfavourable. It never creates an implicit alternate route.

The client defaults to an 8 MiB **raw** state size cap, constrained further by
both endpoints. An operator may explicitly request `--max-state-mib 1..32`
when supported; base64 payloads are larger, so the server and bridge body
limits must also accommodate the envelope. No unbounded streaming or external
KV format is accepted. Network operation timeouts are 15 seconds for metadata,
120 for export/import, and 180 for raw prefill/decode. Mutating requests are
not silently retried after transport failure.

## Explicit cold prefill and greedy raw-token decode

Only use exact token IDs from the selected model's known tokenizer and prompt
format. This is not a replacement for chat templating. Save a bounded JSON
object of the form `{"tokens":[1,2,3],"anchor":4}` to stdin (these numbers are
illustrative, not a valid universal model prompt). The anchor is the next
token to evaluate and is deliberately excluded from the exported prefix.

```sh
kitt inference placement gpu-prefill gpu-decode --model MODEL \
  --link-mbps 100 --overhead-ms 20 --tokens-stdin --prefill --generate 16 \
  < token-input.json
```

The diagnostic calculates the canonical prefix fingerprint locally, sends no
tokens or state, and includes the source compute cost and the negotiated
maximum state size. If it recommends transfer, repeat with
`--execute --prefix-sha256 DIGEST` and the same stdin. An executing cold
placement also checks the actual source prefill duration and resulting state
size before export. All requests remain on the two explicitly named origins.
Raw decode is invoked only on the target after its import receipt, requires
verified cached-token count exactly equal to the supplied prefix length, and
returns token IDs (text can be unavailable) with observed duration. No
fallback generation or automatic chat routing is performed.

If fresh measured server prefill TPS is unavailable, explicit
`--source-prefill-tps` and `--target-prefill-tps` may supply rates measured on
these exact resident configurations. Results identify operator calibration
versus server observations. These numbers are never inferred from model
descriptors. The input and opaque state are never included in diagnostic
output or errors.

Import confirmation is not a cache hit. Raw decode verifies actual cache
reuse, but output parity against an independent cold reference and any
hardware speedup require separate matched benchmark qualification. The
diagnostic reports those claims as unverified.
