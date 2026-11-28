# Phase 0 findings

Probed 2026-11-28 from a residential UK IP, one request per source (`spikes/probe.py`).

| Source | Plain httpx | curl_cffi (Chrome) | What comes back |
|---|---|---|---|
| Rightmove | 200 | 200 | `__NEXT_DATA__` JSON with property URLs + lat/lng |
| OpenRent | 200 | 200 | Inline JS arrays (`PROPERTYIDS`, `PROPERTYLISTLATITUDES`, `prices`, `bedrooms`…) — **all ~6.2k London listings in one response**; `prices_max` param was ignored, so filter locally |
| SpareRoom | 200 | 200 | `search.pl?...` redirects to `/flatshare/?search_id=…`; ~11 results/page as HTML. En-suite / flatmate count likely need the detail page |
| Zoopla | **403** | 200 | Cloudflare bot management; Chrome TLS impersonation gets 28 listings with lat/lng |

## Still unknown

- Behaviour from datacenter IPs (GitHub Actions). Zoopla is the most likely to block; if so it moves to email-alert ingestion.
- Rate-limit thresholds — keep polling modest (every 30–60 min, detail fetch only for new listings).
