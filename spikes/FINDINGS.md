# Phase 0 findings

Probed 2026-11-28 from a residential UK IP, one request per source (`spikes/probe.py`).

| Source | Plain httpx | curl_cffi (Chrome) | What comes back |
|---|---|---|---|
| Rightmove | 200 | 200 | `__NEXT_DATA__` JSON with property URLs + lat/lng |
| OpenRent | 200 | 200 | Inline JS arrays (`PROPERTYIDS`, `PROPERTYLISTLATITUDES`, `prices`, `bedrooms`…) — **all ~6.2k London listings in one response**; `prices_max` param was ignored, so filter locally |
| SpareRoom | 200 | 200 | `search.pl?...` redirects to `/flatshare/?search_id=…`; ~11 results/page as HTML. En-suite / flatmate count likely need the detail page |
| Zoopla | **403** | 200 | Cloudflare bot management; Chrome TLS impersonation gets 28 listings with lat/lng |

SpareRoom note: `/flatshare/london` returns results directly (~180KB); the `search.pl?...` form URL only works with a cookie session.

## From GitHub Actions (Azure, US) — 2026-11-28

| Source | Result | Blocker |
|---|---|---|
| Rightmove | ✅ 200, data present | — |
| SpareRoom | ✅ 200, data present | — |
| OpenRent | ❌ 405 | AWS WAF "Human Verification" (CAPTCHA) on datacenter IPs |
| Zoopla | ❌ 403 | Cloudflare "Just a moment…" JS challenge, even with Chrome TLS impersonation |

## Decision

- **Scrape directly from Actions:** Rightmove, SpareRoom.
- **OpenRent:** paid OpenRent listings are syndicated to Rightmove, so some arrive that way (overlap unmeasured). OpenRent alert emails cover the rest.
- **Zoopla:** saved-search alert emails → Gmail ingestion. Detail pages are blocked from Actions too, so use what the email carries and geocode the address.
- Optional later: a self-hosted runner on the laptop for best-effort Zoopla/OpenRent enrichment whenever it's awake.
- Rate limits still unknown — keep polling modest (every 30–60 min, detail fetch only for new listings).
