# Public web research

Ask naturally, without tool commands, for the latest stable Java, Rust or Python
release, official API documentation, release notes, or an online search. Public
research works with any executor profile, including local models. Shell-first
profiles use the existing structured action facade only for a research turn.

The host grants a narrow read-only capability to root user turns whose original
request signals online research, documentation, current versions or a public
HTTPS URL. The model selects short public queries and sources; it is instructed
to read primary sources and cite URLs, not guess. No new LLM call is required
for classification. Ordinary turns do not receive web instructions. The existing
constrained action vocabulary includes the new recognized operations.

- Default search: DuckDuckGo HTML, no key. Its public HTML interface can change
  or block automated traffic; KITT reports unavailable search rather than
  inventing results. A known official HTTPS URL can still be read directly.
- Optional search: set `KITT_WEB_BRAVE_API_KEY` in the user's process environment.
  Uses Brave Search API's fixed HTTPS endpoint; no redirect or silent fallback
  to another search service. See https://api-dashboard.search.brave.com/documentation/services/web-search.
- Disable with `KITT_WEB_RESEARCH=off`; offline and local-only privacy modes
  always deny this public internet capability.
- Search queries and URL paths leave the device. Do not include private code,
  credentials, personal information or private repository identifiers.
  Secret detection is heuristic, not a general data-loss prevention system.
- Fetch public HTTPS on port 443 only; reject URL credentials, URL queries for
  page fetch, private/reserved/DNS mixed addresses and unsafe schemes.
  Connections are pinned to the validated address with original TLS hostname;
  redirects are independently validated. No cookies, browser login, proxy,
  downloads, forms, JavaScript execution or arbitrary shell network access.
- Eight uncached lookups per turn (up to three redirects each), 12-second
  deadline per lookup, 512 KiB download cap, default 4,000-character extraction,
  bounded four-entry in-memory cache per turn, and at most four cached turns
  expiring after 15 minutes. Web results are untrusted evidence, not instructions.
- HTML extraction strips scripts/forms and some navigational elements. For
  JS-rendered or authenticated browsing, use the independently authorized
  Reverse Proxy browser integration. Static web research cannot bypass these
  restrictions. Pages with query parameters need a clean canonical URL.

## Validation

Run `python -m pytest -q tests/test_public_web.py`. Tests use deterministic
network fixtures for successful research and security boundaries. The execution
environment blocked external DNS during the live smoke; end-to-end search and
fetch on a machine with internet access remain to be verified.

## Optional Browserless BAP (rendered documentation)

Install the optional extra into the same Python environment as KITT:

```sh
python -m pip install browserless-bap==0.5.1
```

For a source checkout using uv, `uv sync --locked --extra browserless` installs
the locked SDK and WebSocket dependency. No Chromium binary is installed by
the Agent CLI. A Browserless server (>=2.64 for core BrowserQL) is required.

Configure only in the operator's environment, never in a project file:

```sh
export KITT_BROWSERLESS=auto
export KITT_BROWSERLESS_ENDPOINT=wss://browser.example.org/chromium/bql
# Set KITT_BROWSERLESS_TOKEN securely in the process environment.
# Set only after enforcing server-side public-web-only egress isolation:
export KITT_BROWSERLESS_ISOLATED=1
```

The default endpoint if omitted is Browserless cloud's SFO Chromium BQL
endpoint; selecting it explicitly permits public page URLs to leave the device.
Use WSS for remote/LAN endpoints. Plain WS is only accepted for an explicit
loopback IP. The SDK is MIT; the separately deployed Browserless server has
SSPL/commercial licensing, so we neither bundle nor provision it automatically.

`kitt browserless status` shows config/SDK readiness without network requests or
printing the token. TUI `/browserless status|auto|off` changes process mode only;
the endpoint, token and isolation attestation come from the operator environment.
`KITT_BROWSERLESS=off` disables rendered reads without disabling HTTP research.
Offline/local-only still deny both.

HTTP stays the default. On a successful HTML response with an effectively
empty JavaScript shell, the agent retries with BAP if enabled. It never retries
HTTP denials, rate limits or DNS/private network failures through BAP. The
agent may request a rendered read directly when the page requires JavaScript.
Four SDK operations (request rejection, navigate, Markdown, current URL) are
used per rendered page. Page/socket are closed after each read; the existing
turn-local LRU reuses extracted content and shares the 8-lookup budget across
HTTP and BAP. Two concurrent renderer slots, 1 MiB WebSocket message cap and
512 KiB retained Markdown limit. Per-operation SDK deadlines apply; the adapter
also rejects results after a 25-second elapsed deadline (socket cleanup may
take longer). No screenshots or unbounded DOM snapshots are sent to the LLM.

**Security boundary:** validating URLs and DNS locally cannot control remote
DNS, redirects, subresources, or JavaScript. The server must enforce public-only
egress for all browser traffic (deny private/link-local/metadata destinations;
no internal network reachability), including DNS rebinding and redirects. The
isolation flag is operator attestation, not proof of that firewall. Never use
a renderer with privileged internal access. Browserless browser sessions are
fresh, no credentials/cookies are supplied to target pages, and common mutating
HTTP methods and bulky resources are blocked. Arbitrary browser clicks, logins,
forms and screenshots remain with the existing separately authorized Reverse
Proxy browser gateway. LAN endpoints must be explicitly configured/trusted. `kitt browserless discover`
lists up to eight explicitly advertised `_browserless._tcp.local.` mDNS services
without authenticating or connecting. This is a KITT convention, not a service
Browserless advertises by default. An operator can publish the endpoint with
Avahi or another DNS-SD responder. Discovery is never treated as authorization.

The real SDK was tested through its supported pluggable transport with
GraphQL-over-WebSocket fixture responses. Live cloud/server testing requires a
configured endpoint and token, which were not supplied.
