"""Phase 0 feasibility check: can each source be fetched, and does the response carry listing data?

Sends one request per source per client (plain httpx vs curl_cffi impersonating Chrome).
Usage: uv run python spikes/probe.py
"""

import re
import sys
import time

import httpx
from curl_cffi import requests as cffi

SOURCES = {
    "rightmove": (
        "https://www.rightmove.co.uk/property-to-rent/find.html"
        "?locationIdentifier=REGION%5E87490&maxPrice=2500&minBedrooms=1",
        [r"__NEXT_DATA__", r'"propertyUrl"', r'"latitude"'],
    ),
    "openrent": (
        "https://www.openrent.co.uk/properties-to-rent/london?term=London&prices_max=2500",
        [r"PROPERTYIDS", r"PROPERTYLISTLATITUDES"],
    ),
    "spareroom": (
        "https://www.spareroom.co.uk/flatshare/search.pl"
        "?flatshare_type=offered&location_type=area&search=London&max_rent=1200&per=pcm",
        [r"listing-result", r"data-listing-id", r"pcm|pw"],
    ),
    "zoopla": (
        "https://www.zoopla.co.uk/to-rent/property/london/?price_frequency=per_month&price_max=2500",
        [r"listingId|listing_id", r"__NEXT_DATA__|self.__next_f"],
    ),
}

BROWSER_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}


def fetch_httpx(url: str) -> tuple[int, str]:
    headers = {**BROWSER_HEADERS, "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
               "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"}
    r = httpx.get(url, headers=headers, follow_redirects=True, timeout=20)
    return r.status_code, r.text


def fetch_cffi(url: str) -> tuple[int, str]:
    r = cffi.get(url, impersonate="chrome", headers=BROWSER_HEADERS, timeout=20)
    return r.status_code, r.text


def main() -> None:
    only = set(sys.argv[1:])
    for name, (url, markers) in SOURCES.items():
        if only and name not in only:
            continue
        for client, fetch in (("httpx", fetch_httpx), ("curl_cffi", fetch_cffi)):
            try:
                status, body = fetch(url)
            except Exception as e:  # report and move on: this is a probe
                print(f"{name:10} {client:9} ERROR {type(e).__name__}: {e}")
                continue
            found = [m for m in markers if re.search(m, body)]
            blocked = bool(re.search(r"cf-chl|challenge-platform|Just a moment|captcha|Access Denied",
                                     body, re.I))
            print(f"{name:10} {client:9} {status} {len(body):>8}B markers={len(found)}/{len(markers)}"
                  f"{' BLOCK-PAGE' if blocked else ''}")
            time.sleep(2)


if __name__ == "__main__":
    main()
