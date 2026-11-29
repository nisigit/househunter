"""UK postcode geocoding via postcodes.io (free, no key; Open Data from ONS and Royal Mail).

A full postcode ("E8 3QX") pins a home to within ~100m. An outcode ("E8") gives the district's centre,
which can be a couple of km from the home, so callers mark those locations approximate.

Lookups are throttled and cached for the life of the Geocoder (one poll). After a few failures in a row the
Geocoder stops asking for the rest of the poll, so an outage costs seconds rather than a timeout per listing
(listings it couldn't locate are retried on a later poll). Errors carry no URL: it holds the postcode, so log
only counts and exception type names.
"""

import logging
import re
import time

import httpx

log = logging.getLogger("househunter.postcodes")

API = "https://api.postcodes.io"
FULL_POSTCODE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?)\s*(\d[ABD-HJLNP-UW-Z]{2})\b")
OUTCODE = re.compile(r"^[A-Z]{1,2}\d[A-Z\d]?$")

LatLng = tuple[float, float]


def full_postcode(text: str | None) -> str | None:
    """The last full postcode in `text`, normalised to "E8 3QX"."""
    found = FULL_POSTCODE.findall((text or "").upper())
    return f"{found[-1][0]} {found[-1][1]}" if found else None


class Unavailable(Exception):
    """postcodes.io didn't answer (network, 5xx, rate limit): worth retrying on a later poll."""


class Geocoder:
    MAX_FAILURES_IN_A_ROW = 3

    def __init__(self, client: httpx.Client | None = None, min_interval: float = 0.25):
        self.client = client or httpx.Client(base_url=API, timeout=10, headers={"User-Agent": "househunter"})
        self.min_interval = min_interval
        self._last = 0.0
        self._cache: dict[str, LatLng | None] = {}
        self.requests_made = 0
        self.failures = 0
        self._failures_in_a_row = 0

    def postcode(self, postcode: str) -> LatLng | None:
        """Centre of a full postcode, or None if postcodes.io doesn't know it. Raises Unavailable."""
        return self._lookup(f"/postcodes/{postcode.replace(' ', '')}")

    def outcode(self, outcode: str) -> LatLng | None:
        """Centre of a postcode district, or None if unknown. Raises Unavailable."""
        if not OUTCODE.match(outcode.upper()):
            return None
        return self._lookup(f"/outcodes/{outcode.upper()}")

    def _lookup(self, path: str) -> LatLng | None:
        if path in self._cache:
            return self._cache[path]
        if self._failures_in_a_row >= self.MAX_FAILURES_IN_A_ROW:
            raise Unavailable("gave up for this poll")
        wait = self._last + self.min_interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()
        self.requests_made += 1
        try:
            r = self.client.get(path)
        except httpx.HTTPError as e:
            self._failed()
            raise Unavailable(type(e).__name__) from None
        if r.status_code not in (200, 404):
            self._failed()
            raise Unavailable(f"HTTP {r.status_code}")
        self._failures_in_a_row = 0
        if r.status_code == 404:
            self._cache[path] = None
            return None
        try:
            result = r.json()["result"]
            found = (float(result["latitude"]), float(result["longitude"]))
        except (ValueError, KeyError, TypeError):  # unexpected body, or a postcode with no coordinates
            found = None
        self._cache[path] = found
        return found

    def _failed(self) -> None:
        self.failures += 1
        self._failures_in_a_row += 1
