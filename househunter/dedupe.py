"""Cross-source duplicates: the same flat listed on several sites, shown and emailed as one.

Listings we believe are the same property share `listings.group_id` (null = on its own). A group holds at
most one listing per source. The rules lean hard towards *not* merging: a wrong merge hides a real option,
a missed one only shows the flat twice.

Two listings are the same flat only if all of these hold (`mismatch` returns the first that fails):

- different sources, same kind;
- same bedroom count, or one of them unknown; bathrooms, furnishing and en-suite (rooms) don't contradict,
  and availability dates aren't more than two weeks apart, wherever both sides state them;
- price within £10 or 1%, whichever is more, after normalising to pcm;
- first listed within three weeks of each other (a flat re-let months later is a new option);
- nothing contradicts: outcodes, full postcodes, agent references, flat numbers and street names agree
  wherever both sides state them, and the map pins aren't far apart;
- something positive pins the location: both pins precise and within 40m (whole properties only: a house
  share often lets identical rooms at one rent), the same full postcode, or the same agent reference.

An approximate pin (`location_approx`: a postcode district's centre, from email alerts) is never precise,
however many decimals it has: every listing in the district gets the same point. It's no evidence either way,
so pin distances aren't compared at all when either side has one (the outcodes still must agree).

On top of the pair rules, a merge must be unambiguous: the two listings have exactly the same look-alikes
(counting each other), so every listing in that neighbourhood looks like every other, and the user split
none of them apart (`listing_splits`). Two identical flats in one block at one price, both on Rightmove,
so never merge with a Zoopla ad that could be either; nor does an ad that fits both "Flat 2" and "Flat 3".
A listing joins an existing group only if it passes the pair rules against every member. Groups are never
broken up automatically; "Not the same flat" in the web app is the undo.

Titles aren't compared: Rightmove's are generic ("2 bedroom flat") and SpareRoom's are the advertiser's
headline, so they say nothing either way. A source that exposes the agent's own reference can put it in
`Listing.raw["agent_ref"]`.
"""

import logging
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from househunter import db
from househunter.geo import haversine_m
from househunter.models import Listing
from househunter.sources import outcode_from

log = logging.getLogger("househunter.dedupe")

NEAR_M = 40  # two precise pins this close are the same building
FAR_M = 120  # two precise pins further apart than this are different buildings, whatever else agrees
NEVER_M = 500  # even rough pins this far apart can't be the same flat
SAME_PLACE_M = 100  # close enough to reuse a group-mate's commute times
WINDOW = timedelta(days=21)
AVAILABLE_WITHIN = timedelta(days=14)
LOOKBACK = timedelta(days=60)  # listings first seen this recently get checked when (re-)sighted

_POSTCODE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?)\s*(\d[A-Z]{2})\b")
_UNIT = re.compile(r"\b(?:flat|apartment|apt|unit)\s*(\d+[a-z]?)\b")
_WORD = re.compile(r"[a-z0-9]+")
# Words that end a street name. Not "green", "park", "hill" or "court": those are as often an area or a block.
_STREET_TYPES = {
    "road": "road", "rd": "road", "street": "street", "st": "street", "lane": "lane", "ln": "lane",
    "avenue": "avenue", "ave": "avenue", "grove": "grove", "gardens": "gardens", "gdns": "gardens",
    "place": "place", "pl": "place", "square": "square", "sq": "square", "crescent": "crescent",
    "terrace": "terrace", "close": "close", "way": "way", "drive": "drive", "mews": "mews", "row": "row",
    "walk": "walk", "parade": "parade", "rise": "rise",
}


@dataclass(frozen=True)
class Facts:
    """What duplicate detection looks at, from a listing row or a Listing."""
    id: str
    source: str
    kind: str
    price_pcm: int
    bedrooms: int | None = None
    lat: float | None = None
    lng: float | None = None
    address: str | None = None
    outcode: str | None = None
    ensuite: bool | None = None
    agent_ref: str | None = None
    bathrooms: int | None = None
    available_from: date | None = None
    furnished: str | None = None
    first_seen: datetime | None = None
    group_id: int | None = None
    location_approx: bool = False  # lat/lng is a postcode district's centre, not the home

    @classmethod
    def of(cls, lst: Listing, first_seen: datetime | None = None) -> "Facts":
        return cls(lst.id, lst.source, lst.kind, lst.price_pcm, lst.bedrooms, lst.lat, lst.lng, lst.address,
                   lst.outcode, lst.ensuite, _ref(lst.raw.get("agent_ref")), lst.bathrooms, lst.available_from,
                   lst.furnished, first_seen, location_approx=lst.location_approx)

    @classmethod
    def from_row(cls, r: dict) -> "Facts":
        return cls(r["id"], r["source"], r["kind"], r["price_pcm"], r["bedrooms"], r["lat"], r["lng"],
                   r["address"], r["outcode"], r["ensuite"], _ref(r["agent_ref"]), r["bathrooms"],
                   r["available_from"], r["furnished"], r["first_seen_at"], r["group_id"], r["location_approx"])


# ── Pair rules ────────────────────────────────────────────────────────────

def mismatch(a: Facts, b: Facts) -> str | None:
    """Why a and b aren't the same flat, or None if they are."""
    if a.source == b.source:
        return "same source"
    if a.kind != b.kind:
        return "kind"
    if a.bedrooms is not None and b.bedrooms is not None and a.bedrooms != b.bedrooms:
        return "bedrooms"
    if abs(a.price_pcm - b.price_pcm) > price_tolerance(a.price_pcm, b.price_pcm):
        return "price"
    if a.ensuite is not None and b.ensuite is not None and a.ensuite != b.ensuite:
        return "en-suite"
    if a.bathrooms and b.bathrooms and a.bathrooms != b.bathrooms:  # 0 is a site's "unknown"
        return "bathrooms"
    fa, fb = furnishing(a.furnished), furnishing(b.furnished)
    if fa and fb and fa != fb:
        return "furnishing"
    if a.available_from and b.available_from and abs(a.available_from - b.available_from) > AVAILABLE_WITHIN:
        return "available dates"
    if a.first_seen and b.first_seen and abs(a.first_seen - b.first_seen) > WINDOW:
        return "listed weeks apart"
    oa, ob = _outcode(a), _outcode(b)
    if oa and ob and oa != ob:
        return "outcode"
    pa, pb = postcode(a.address), postcode(b.address)
    if pa and pb and pa != pb:
        return "postcode"
    if a.agent_ref and b.agent_ref and a.agent_ref != b.agent_ref:
        return "agent reference"
    if reason := address_conflict(a.address, b.address):
        return reason
    dist = None if a.location_approx or b.location_approx else distance_m(a, b)  # a district centre: no evidence
    both_precise = precise(a) and precise(b)
    if dist is not None and (dist > NEVER_M or (both_precise and dist > FAR_M)):
        return "pins apart"
    near = both_precise and dist is not None and dist <= NEAR_M and a.kind == "whole"
    if not (near or (pa and pa == pb) or (a.agent_ref and a.agent_ref == b.agent_ref)):
        return "location not confirmed"
    return None


def same_flat(a: Facts, b: Facts) -> bool:
    return mismatch(a, b) is None


def price_tolerance(a: int, b: int) -> int:
    """Weekly rents converted to pcm land a few pounds apart depending on the site's multiplier."""
    return max(10, round(max(a, b) * 0.01))


def furnishing(text: str | None) -> str | None:
    """'furnished' / 'unfurnished', or None when unknown, partial or either ('Furnished or unfurnished')."""
    t = (text or "").lower()
    if not t or " or " in t or "part" in t or "flexible" in t:
        return None
    return "unfurnished" if "unfurnished" in t else "furnished" if "furnished" in t else None


def precise(f: Facts) -> bool:
    """A pin with at least 4 decimal places (~10m). Fewer means the site rounded it to hide the address.
    A postcode district's centre is never precise, however it's written."""
    return (not f.location_approx and f.lat is not None and f.lng is not None
            and _decimals(f.lat) >= 4 and _decimals(f.lng) >= 4)


def distance_m(a: Facts, b: Facts) -> float | None:
    if a.lat is None or a.lng is None or b.lat is None or b.lng is None:
        return None
    return haversine_m(a.lat, a.lng, b.lat, b.lng)


def postcode(address: str | None) -> str | None:
    """Full postcode ('E8 2AA') if the address has one."""
    m = _POSTCODE.search((address or "").upper())
    return f"{m.group(1)} {m.group(2)}" if m else None


def address_conflict(a: str | None, b: str | None) -> str | None:
    """Flat numbers, street names, or house numbers on a shared street, that differ."""
    ua, ub = _units(a), _units(b)
    if ua and ub and not ua & ub:
        return "flat number"
    sa, sb = streets(a), streets(b)
    if sa and sb:
        shared = sa.keys() & sb.keys()
        if not shared:
            return "street"
        if any(sa[s] and sb[s] and sa[s] != sb[s] for s in shared):
            return "house number"
    return None


def streets(address: str | None) -> dict[str, str | None]:
    """Street names in an address, each with the house number before it if there is one.
    'Flat 2, 12 Kingsland Rd, London E8' -> {'kingsland road': '12'}."""
    out: dict[str, str | None] = {}
    for part in (address or "").lower().replace("'", "").split(","):
        words = _WORD.findall(part)
        for i, w in enumerate(words):
            if w in _STREET_TYPES and i > 0 and not words[i - 1].isdigit():
                number = words[i - 2] if i > 1 and words[i - 2][0].isdigit() else None
                out[f"{words[i - 1]} {_STREET_TYPES[w]}"] = number
    return out


def _units(address: str | None) -> set[str]:
    return set(_UNIT.findall((address or "").lower()))


def _outcode(f: Facts) -> str | None:
    return (f.outcode or outcode_from(f.address) or "").upper() or None


def _decimals(x: float) -> int:
    s = repr(float(x))
    return len(s.split(".")[1].rstrip("0")) if "." in s and "e" not in s else 0


def _ref(v) -> str | None:
    s = re.sub(r"[^A-Z0-9]", "", str(v or "").upper())
    return s or None


# ── Linking ───────────────────────────────────────────────────────────────

class Pool:
    """In-memory lookup of possible duplicates, bucketed by kind and outcode and sorted by price."""

    def __init__(self, facts: Iterable[Facts]):
        self.buckets: dict[tuple[str, str | None], list[Facts]] = defaultdict(list)
        for f in facts:
            self.buckets[(f.kind, _outcode(f))].append(f)
        for b in self.buckets.values():
            b.sort(key=lambda f: f.price_pcm)
        self.prices = {k: [f.price_pcm for f in b] for k, b in self.buckets.items()}

    def look_alikes(self, me: Facts) -> list[Facts]:
        """Listings that pass the pair rules with `me`."""
        oc = _outcode(me)
        keys = [(me.kind, oc), (me.kind, None)] if oc else [k for k in self.buckets if k[0] == me.kind]
        tol = price_tolerance(me.price_pcm, me.price_pcm) + 1
        out = []
        for k in keys:
            bucket, prices = self.buckets.get(k, []), self.prices.get(k, [])
            for f in bucket[bisect_left(prices, me.price_pcm - 2 * tol):bisect_right(prices, me.price_pcm + 2 * tol)]:
                if f.id != me.id and same_flat(me, f):
                    out.append(f)
        return out


_FACT_COLS = """id, source, kind, price_pcm, bedrooms, lat, lng, address, outcode, ensuite,
                raw->>'agent_ref' as agent_ref, bathrooms, available_from, furnished, first_seen_at, group_id,
                location_approx"""


def link_pending(conn) -> int:
    """Group each listing sighted since its last check (new, re-seen, or never checked: the backfill) with
    its duplicates. Safe to run on every poll. Returns the number of merges.

    Both windows count from first_seen_at, not last_seen_at: a look-alike has to be first seen within WINDOW
    of the listing, so the pool holds every possible look-alike of every listing checked, including ones
    not sighted for months. (Most listings are sighted only near the top of a search, so a long-running
    featured ad is re-sighted every poll while its twin isn't; a pool by last sighting would drop the twin
    and let the featured ad merge with a third site's ad that could be either.)"""
    todo = [r["id"] for r in conn.execute(
        """select id from listings where first_seen_at > now() - %s and (dedupe_at is null or dedupe_at < last_seen_at)
           order by first_seen_at, id""", (LOOKBACK,))]
    if not todo:
        return 0
    pool = Pool(Facts.from_row(r) for r in conn.execute(
        f"select {_FACT_COLS} from listings where first_seen_at > now() - %s", (LOOKBACK + WINDOW,)))
    by_id = {f.id: f for b in pool.buckets.values() for f in b}
    todo = [lid for lid in todo if lid in by_id]  # a listing stored between the two queries waits a poll
    joined = sum(link(conn, pool, by_id[lid]) for lid in todo)
    conn.execute("update listings set dedupe_at = now() where id = any(%s)", (todo,))
    log.info("duplicates: checked %d listings, %d merges", len(todo), joined)
    return joined


def link(conn, pool: Pool, me: Facts) -> int:
    """Join `me` with each look-alike that has exactly the same look-alikes (counting each other), unless
    the user split two of them apart. Anything less is ambiguous: a third ad that looks like both flat 2
    and flat 3, two look-alikes on one site, a chain where A~B and B~C but not A~C. Returns merges made."""
    near = {f.id: f for f in pool.look_alikes(me)}
    hood = set(near) | {me.id}
    if not near or conn.execute("select 1 from listing_splits where a = any(%(x)s) and b = any(%(x)s) limit 1",
                                {"x": list(hood)}).fetchone():
        return 0
    return sum(join(conn, me.id, other.id) for other in near.values()
               if (me.group_id is None or other.group_id != me.group_id)
               and {f.id for f in pool.look_alikes(other)} | {other.id} == hood)


def join(conn, a_id: str, b_id: str) -> int:
    """Put the groups of a and b together if every cross pair passes the rules. Returns 1 if it did.
    One transaction, holding the members' rows, so a split in the web app can't slip in between.
    Commute times aren't copied here: refresh_commutes copies them and re-checks the profile's limit."""
    with conn.transaction():
        # Lock both groups in id order, as split_listing does, so the two can't deadlock.
        conn.execute("""select 1 from listings where id = any(%(ids)s)
                        or group_id in (select group_id from listings where id = any(%(ids)s)) order by id for update""",
                     {"ids": [a_id, b_id]})
        a, b = members(conn, a_id), members(conn, b_id)
        a_ids, b_ids = {f.id for f in a}, {f.id for f in b}
        if a_ids & b_ids or {f.source for f in a} & {f.source for f in b}:
            return 0
        if any(not same_flat(x, y) for x in a for y in b):
            return 0
        if conn.execute("""select 1 from listing_splits where (a = any(%(x)s) and b = any(%(y)s))
                           or (a = any(%(y)s) and b = any(%(x)s)) limit 1""",
                        {"x": list(a_ids), "y": list(b_ids)}).fetchone():
            return 0
        gid = next((f.group_id for f in a + b if f.group_id is not None), None)
        if gid is None:
            gid = conn.execute("select nextval('listing_group_ids') as g").fetchone()["g"]
        conn.execute("update listings set group_id = %s where id = any(%s)", (gid, list(a_ids | b_ids)))
        sync_states(conn, gid)
    return 1


def members(conn, listing_id: str) -> list[Facts]:
    """The listing and its group-mates."""
    return [Facts.from_row(r) for r in conn.execute(
        f"""select {_FACT_COLS} from listings where id = %(id)s
            or group_id = (select group_id from listings where id = %(id)s)""", {"id": listing_id})]


def sync_states(conn, group_id: int) -> None:
    """Per profile, give every copy in the group the strongest review state any copy has, and mark them all
    sent if any was: the flat was emailed, whichever site's listing carried it."""
    conn.execute(
        f"""update matches m set state = best.state, notified_at = coalesce(m.notified_at, best.notified_at)
           from listings l, (
               select m2.profile_id, min(m2.notified_at) as notified_at,
                      (array_agg(m2.state order by {db.STATE_RANK.format("m2.state")} desc))[1] as state
               from matches m2 join listings l2 on l2.id = m2.listing_id
               where l2.group_id = %(g)s group by m2.profile_id) best
           where l.id = m.listing_id and l.group_id = %(g)s and m.profile_id = best.profile_id
             and (m.state <> best.state or (m.notified_at is null and best.notified_at is not null))""",
        {"g": group_id},
    )


def reuse_commutes(conn, listing_id: str) -> int:
    """Copy commute times a group-mate at the same spot already has, so TfL isn't asked twice.
    Never from or to an approximate location: a district centre within 100m of a pin says nothing about
    where the home is. Returns how many were copied."""
    rows = conn.execute(
        """select me.lat, me.lng, o.lat as olat, o.lng as olng, c.dest_key, c.minutes, c.summary
           from listings me join listings o on o.group_id = me.group_id and o.id <> me.id
           join commutes c on c.listing_id = o.id
           where me.id = %s and me.lat is not null and me.lng is not null and o.lat is not null and o.lng is not null
             and not me.location_approx and not o.location_approx
             and not exists (select 1 from commutes mine where mine.listing_id = me.id and mine.dest_key = c.dest_key)
           order by c.computed_at desc""",
        (listing_id,),
    )
    copied: set[str] = set()
    for r in rows:
        if r["dest_key"] not in copied and haversine_m(r["lat"], r["lng"], r["olat"], r["olng"]) <= SAME_PLACE_M:
            db.save_commute(conn, listing_id, r["dest_key"], r["minutes"], r["summary"])
            copied.add(r["dest_key"])
    return len(copied)
