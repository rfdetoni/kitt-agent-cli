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
