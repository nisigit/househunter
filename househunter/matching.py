"""Profile criteria and listing matching.

A criterion the listing has no data for doesn't reject it: it's recorded in `unverified`
so the UI can flag it (e.g. "en-suite not confirmed"). A criterion with data that fails rejects.

An approximate location (a postcode district's centre, from email alerts) can't confirm an area, station
distance or commute, so those are flagged; it rejects only when even the most generous reading fails.
"""

from dataclasses import dataclass, field
from datetime import date

from househunter.commute import Destination
from househunter.geo import distance_to_ring_m, haversine_m, point_in_polygon
from househunter.models import Kind, Listing, RoomOption
from househunter.sources import SourceQuery

# How far a home can be from its postcode district's centre. Inner London districts are 1-3km across,
# outer ones larger; this errs towards keeping a listing (flagged) over dropping it.
APPROX_M = 2500
APPROX_COMMUTE_MIN = 15  # commute time slack for the same uncertainty


@dataclass
class Area:
    """One of: polygon (GeoJSON ring [[lng, lat], ...]), circle (center [lng, lat] + radius_m), outcodes."""
    polygon: list[list[float]] | None = None
    center: list[float] | None = None
    radius_m: float | None = None
    outcodes: list[str] | None = None
    label: str | None = None  # display only, e.g. "1.5km around Dalston Junction"

    def contains(self, lst: Listing) -> bool | None:
        if self.outcodes is not None:
            return lst.outcode.upper() in {o.upper() for o in self.outcodes} if lst.outcode else None
        if lst.lat is None or lst.lng is None:
            return None
        if self.polygon:
            inside = point_in_polygon(lst.lat, lst.lng, self.polygon)
            if lst.location_approx:  # unknown, unless the district centre is well outside
                return None if inside or distance_to_ring_m(lst.lat, lst.lng, self.polygon) <= APPROX_M else False
            return inside
        if self.center and self.radius_m:
            d = haversine_m(lst.lat, lst.lng, self.center[1], self.center[0])
            if lst.location_approx:
                return None if d <= self.radius_m + APPROX_M else False
            return d <= self.radius_m
        return None


@dataclass
class Criteria:
    kinds: list[Kind] = field(default_factory=lambda: ["whole", "room"])
    min_price_pcm: int | None = None
    max_price_pcm: int | None = None
    min_bedrooms: int | None = None  # whole properties; 0 = studio
    max_bedrooms: int | None = None
    ensuite_only: bool = False  # rooms
    max_sharers: int | None = None  # rooms: other people at full occupancy
    bills_included: bool | None = None  # rooms: True = require
    areas: list[Area] = field(default_factory=list)  # any-of; empty = anywhere
    max_station_m: int | None = None
    station_modes: list[str] | None = None  # None = any TfL mode
    available_by: date | None = None
    commutes: list[Destination] = field(default_factory=list)  # places to get to; optional max minutes each

    @classmethod
    def from_dict(cls, d: dict) -> "Criteria":
        d = dict(d)
        d["areas"] = [Area(**a) for a in d.get("areas", [])]
        d["commutes"] = [Destination(**x) for x in d.get("commutes", [])]
        if isinstance(d.get("available_by"), str):
            d["available_by"] = date.fromisoformat(d["available_by"])
        return cls(**d)

    def source_query(self) -> SourceQuery:
        return SourceQuery(
            kinds=frozenset(self.kinds),
            max_price_pcm=self.max_price_pcm,
            min_bedrooms=self.min_bedrooms,
            max_bedrooms=self.max_bedrooms,
            room_max_price_pcm=self.max_price_pcm,
        )


@dataclass
class Match:
    ok: bool
    reasons: list[str] = field(default_factory=list)  # why it failed
    unverified: list[str] = field(default_factory=list)  # criteria with no data


def match(lst: Listing, c: Criteria, station_m: float | None = None,
          commute_minutes: dict[str, int | None] | None = None) -> Match:
    """`commute_minutes` maps Destination.key to cached journey minutes (None = TfL found no route)."""
    m = Match(ok=True)

    def fail(reason: str) -> None:
        m.ok = False
        m.reasons.append(reason)

    if lst.kind not in c.kinds:
        fail(f"kind {lst.kind}")

    if lst.kind == "room":
        rooms = eligible_rooms(lst, c)
        if rooms is not None and not rooms:
            fail("no room fits price/en-suite")
        elif rooms is None:
            _check_price(lst.price_pcm, c, fail)
            if c.ensuite_only:
                if lst.ensuite is False:
                    fail("not en-suite")
                elif lst.ensuite is None:
                    m.unverified.append("en-suite")
        if c.max_sharers is not None:
            if lst.max_sharers is None:
                m.unverified.append("sharers")
            elif lst.max_sharers > c.max_sharers:
                fail(f"{lst.max_sharers} sharers")
        if c.bills_included:
            if lst.bills_included is None:
                m.unverified.append("bills")
            elif not lst.bills_included:
                fail("bills not included")
    else:
        _check_price(lst.price_pcm, c, fail)
        if lst.bedrooms is None:
            if c.min_bedrooms or c.max_bedrooms is not None:
                m.unverified.append("bedrooms")
        else:
            if c.min_bedrooms is not None and lst.bedrooms < c.min_bedrooms:
                fail(f"{lst.bedrooms} beds")
            if c.max_bedrooms is not None and lst.bedrooms > c.max_bedrooms:
                fail(f"{lst.bedrooms} beds")

    if c.areas:
        verdicts = [a.contains(lst) for a in c.areas]
        if not any(v is True for v in verdicts):
            if any(v is None for v in verdicts):
                m.unverified.append("area")
            else:
                fail("outside areas")

    if c.max_station_m is not None:
        if station_m is not None and lst.location_approx:
            # The home's nearest station is at least station_m - APPROX_M away.
            if station_m - APPROX_M > c.max_station_m:
                fail(f"station {station_m:.0f}m from district centre")
            else:
                m.unverified.append("station")
        elif station_m is None:
            m.unverified.append("station")
        elif station_m > c.max_station_m:
            fail(f"station {station_m:.0f}m")

    if c.available_by and lst.available_from and lst.available_from > c.available_by:
        fail(f"available {lst.available_from}")

    for dest in c.commutes:
        if dest.max_minutes is None:
            continue  # shown, not filtered on
        minutes = (commute_minutes or {}).get(dest.key)
        slack = APPROX_COMMUTE_MIN if lst.location_approx else 0
        if minutes is not None and minutes > dest.max_minutes + slack:
            fail(f"{dest.label} {minutes} min")
        elif (minutes is None or lst.location_approx) and "commute" not in m.unverified:
            m.unverified.append("commute")

    return m


def eligible_rooms(lst: Listing, c: Criteria) -> list[RoomOption] | None:
    """Room options satisfying price + en-suite together, or None if the ad has no per-room data."""
    if not lst.room_options:
        return None
    return [
        r for r in lst.room_options
        if (c.max_price_pcm is None or r.price_pcm <= c.max_price_pcm)
        and (c.min_price_pcm is None or r.price_pcm >= c.min_price_pcm)
        and (not c.ensuite_only or r.ensuite is not False)
    ]


def _check_price(pcm: int, c: Criteria, fail) -> None:
    if c.max_price_pcm is not None and pcm > c.max_price_pcm:
        fail(f"£{pcm} pcm")
    if c.min_price_pcm is not None and pcm < c.min_price_pcm:
        fail(f"£{pcm} pcm")


def coarse_match(lst: Listing, c: Criteria) -> bool:
    """Cheap pre-check on search-card data, to decide whether a detail fetch is worth a request."""
    return match(lst, c).ok
