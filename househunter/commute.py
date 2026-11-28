"""Door-to-door public transport times from listings to a profile's places, via TfL Journey Planner.

Times are for arriving by each place's `arrive_by` on the next weekday, so a weekend poll still plans a
weekday commute. Each (listing, place) result is cached in the `commutes` table and looked up only once.
Powered by TfL Open Data.
"""

import logging
import os
import time
from dataclasses import dataclass
from datetime import date, timedelta

import httpx

log = logging.getLogger("househunter.commute")

API = "https://api.tfl.gov.uk/Journey/JourneyResults/{frm}/to/{to}"
NAMED_LINES = {"tube", "overground"}  # TfL gives "District", "Windrush": add " line"


@dataclass(frozen=True)
class Destination:
    label: str
    lat: float
    lng: float
    max_minutes: int | None = None
    arrive_by: str = "09:00"  # HH:MM, London time

    @property
    def key(self) -> str:
        """Cache key: same place and arrival time means the same journey, whichever profile asks."""
        return f"{self.lat:.5f},{self.lng:.5f}@{self.arrive_by}"


@dataclass(frozen=True)
class Commute:
    minutes: int
    summary: str  # e.g. "Windrush line, District line"


def next_weekday(today: date) -> date:
    d = today + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def leg_label(leg: dict) -> str | None:
    mode = leg["mode"]["name"]
    if mode in ("walking", "cycle"):
        return None
    name = ((leg.get("routeOptions") or [{}])[0].get("name") or "").strip()
    if mode == "bus":
        return f"{name} bus" if name else "Bus"
    if mode in NAMED_LINES and name and not name.lower().endswith("line"):
        return f"{name} line"
    return name or mode.replace("-", " ").capitalize()


def parse_journeys(data: dict) -> Commute | None:
    journeys = data.get("journeys") or []
    if not journeys:
        return None
    best = min(journeys, key=lambda j: j["duration"])
    parts: list[str] = []
    for leg in best["legs"]:
        label = leg_label(leg)
        if label and (not parts or parts[-1] != label):
            parts.append(label)
    return Commute(int(best["duration"]), ", ".join(parts) or "Walk")


class Planner:
    """Throttled TfL Journey Planner client. Without TFL_APP_KEY TfL allows a modest anonymous rate."""

    def __init__(self, app_key: str | None = None, min_interval: float = 1.3, http: httpx.Client | None = None):
        self.app_key = app_key if app_key is not None else os.environ.get("TFL_APP_KEY") or None
        self.min_interval = min_interval if not self.app_key else 0.2
        self.http = http or httpx.Client(timeout=30)
        self.requests_made = 0
        self._last = 0.0

    def commute(self, lat: float, lng: float, dest: Destination, day: date) -> Commute | None:
        """None = TfL found no journey (e.g. the listing is outside its network)."""
        params = {"date": day.strftime("%Y%m%d"), "time": dest.arrive_by.replace(":", ""),
                  "timeIs": "Arriving", "journeyPreference": "LeastTime"}
        if self.app_key:
            params["app_key"] = self.app_key
        url = API.format(frm=f"{lat:.6f},{lng:.6f}", to=f"{dest.lat:.6f},{dest.lng:.6f}")
        for attempt in range(3):
            wait = self._last + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.requests_made += 1
            r = self.http.get(url, params=params)
            if r.status_code == 404:
                return None
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(10 * (attempt + 1))
                continue
            r.raise_for_status()
            return parse_journeys(r.json())
        r.raise_for_status()
        return None
