import logging
import random
import time

from curl_cffi import requests

log = logging.getLogger(__name__)

HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}


class Blocked(Exception):
    """The source served a bot-challenge page instead of content."""


class Client:
    """Polite HTTP client: Chrome TLS fingerprint, jittered delay between requests, retry on 5xx."""

    def __init__(self, min_delay: float = 1.5, max_delay: float = 3.0):
        self.session = requests.Session(impersonate="chrome", headers=HEADERS)
        self.min_delay, self.max_delay = min_delay, max_delay
        self._last = 0.0
        self.requests_made = 0

    def get(self, url: str, **kw) -> requests.Response:
        for attempt in range(3):
            wait = self._last + random.uniform(self.min_delay, self.max_delay) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.requests_made += 1
            r = self.session.get(url, timeout=30, **kw)
            if r.status_code in (403, 405) or "<title>Just a moment" in r.text[:2000]:
                raise Blocked(f"{r.status_code} from {url.split('?')[0]}")
            if r.status_code < 500:
                r.raise_for_status()
                return r
            log.warning("HTTP %s from %s, retrying", r.status_code, url.split("?")[0])
            time.sleep(5 * (attempt + 1))
        r.raise_for_status()
        return r
