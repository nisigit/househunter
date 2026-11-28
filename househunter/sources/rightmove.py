"""Rightmove: search results carry everything we need (coords, price, dates) in __NEXT_DATA__."""

import json
import logging
import re
from collections.abc import Iterator
from datetime import date, datetime
from urllib.parse import urlencode

from househunter.http import Client
from househunter.models import Listing
from househunter.sources import IsKnown, SourceQuery, outcode_from

log = logging.getLogger(__name__)

SOURCE = "rightmove"
BASE = "https://www.rightmove.co.uk"
LONDON = "REGION^87490"
PAGE_SIZE = 24
MAX_INDEX = 1000  # Rightmove refuses to paginate beyond ~42 pages
SORT_NEWEST = 6

_FREQ = {"monthly": "pcm", "weekly": "pw", "yearly": "pa", "daily": "pd", "quarterly": "pq"}
_ROOM_TYPES = {"house share", "flat share", "room"}
_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
_ENSUITE = re.compile(r"\ben[\s-]?suite\b", re.I)


def search_url(query: SourceQuery, rooms: bool, index: int = 0) -> str:
    params: dict[str, str | int] = {
        "locationIdentifier": LONDON,
        "sortType": SORT_NEWEST,
        "index": index,
        "channel": "RENT",
    }
    if max_price := (query.room_max_price_pcm if rooms else query.max_price_pcm):
        params["maxPrice"] = max_price
    if rooms:
        params["mustHave"] = "houseShare"
    else:
        params["dontShow"] = "houseShare"
        if query.min_bedrooms is not None:
            params["minBedrooms"] = query.min_bedrooms
        if query.max_bedrooms is not None:
            params["maxBedrooms"] = query.max_bedrooms
    return f"{BASE}/property-to-rent/find.html?{urlencode(params)}"


def parse_search(html: str, rooms: bool = False) -> tuple[list[Listing], int]:
    """Returns (listings, total result count). `rooms`: page came from the house-share search."""
    m = _NEXT_DATA.search(html)
    if not m:
        raise ValueError("Rightmove page has no __NEXT_DATA__ — layout changed?")
    results = json.loads(m.group(1))["props"]["pageProps"]["searchResults"]
    total = int(str(results.get("resultCount", "0")).replace(",", ""))
    listings = [lst for p in results["properties"] if (lst := parse_property(p, rooms))]
    return listings, total


def parse_property(p: dict, from_room_search: bool = False) -> Listing | None:
    price = p.get("price") or {}
    period = _FREQ.get(price.get("frequency", ""))
    if not period or not price.get("amount"):
        log.info("rightmove %s: skipping, unusable price %r", p.get("id"), price)
        return None
    subtype = (p.get("propertySubType") or "").strip()
    is_room = from_room_search or subtype.lower() in _ROOM_TYPES
    loc = p.get("location") or {}
    features = " ".join(f.get("description", "") for f in p.get("keyFeatures") or [])
    text = f"{p.get('summary', '')} {features}"
    images = (p.get("propertyImages") or {}).get("images") or p.get("images") or []
    bedrooms = p.get("bedrooms")
    if subtype.lower() == "studio" and not is_room:
        bedrooms = 0
    return Listing(
        source=SOURCE,
        source_id=str(p["id"]),
        url=f"{BASE}/properties/{p['id']}",
        kind="room" if is_room else "whole",
        title=p.get("propertyTypeFullDescription") or subtype or "Property",
        price_amount=float(price["amount"]),
        price_period=period,
        lat=loc.get("latitude"),
        lng=loc.get("longitude"),
        address=p.get("displayAddress"),
        outcode=outcode_from(p.get("displayAddress")),
        bedrooms=bedrooms,
        bathrooms=p.get("bathrooms"),
        property_type=subtype or None,
        ensuite=True if is_room and _ENSUITE.search(text) else None,
        available_from=_date(p.get("letAvailableDate")),
        listed_at=_datetime(p.get("firstVisibleDate")),
        image_url=images[0].get("srcUrl") if images else None,
        summary=p.get("summary"),
        agent=(p.get("formattedBranchName") or "").removeprefix(" by ").strip() or None,
        featured=bool(p.get("featuredProperty")),
        raw={"subtype": subtype, "keyFeatures": features, "addedOrReduced": p.get("addedOrReduced")},
        # Whole properties are complete from search. Rooms need the description for en-suite/sharers/bills.
        detail_fetched=not is_room,
    )


_NUMBER_WORDS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve".split())}
_HOUSEMATES = re.compile(
    r"\b(?:with|share[sd]?\s+(?:the\s+)?(?:house|flat|property|home)?\s*with)\s+(\d+|"
    + "|".join(_NUMBER_WORDS) + r")\s+(?:other\s+)?(?:[a-z-]+\s+){0,3}?"
    r"(?:housemates|flatmates|tenants|people|professionals|sharers|females|males|girls|guys)\b",
    re.I,
)
_SHARED_BATH = re.compile(r"\bshared\s+bathroom\b", re.I)
_BILLS = re.compile(
    r"\bbills?\b(?![^.]{0,40}\b(?:not|excluded|extra)\b)[^.]{0,40}?\binc(?:luded|lusive|l\b|\.)"
    r"|\ball[\s-]inclusive\b", re.I)
_TAG = re.compile(r"<[^>]+>")


def page_model(html: str) -> dict:
    """Decode window.__PAGE_MODEL: a JSON string holding a flat array where values reference indexes."""
    start = html.index("{", html.index("window.__PAGE_MODEL"))
    outer, _ = json.JSONDecoder().raw_decode(html, start)
    arr = json.loads(outer["data"])

    def resolve(v, depth=0):
        if depth > 8:
            return None
        if isinstance(v, dict):
            return {k: resolve(arr[i], depth + 1) if isinstance(i, int) and i >= 0 else None for k, i in v.items()}
        if isinstance(v, list):
            return [resolve(arr[i], depth + 1) if isinstance(i, int) and i >= 0 else None for i in v]
        return v

    return resolve(arr[arr[0]["propertyData"]])


def parse_detail(html: str, listing: Listing) -> Listing:
    pd = page_model(html)
    desc = _TAG.sub(" ", ((pd.get("text") or {}).get("description") or "")).replace("\xa0", " ")
    desc = re.sub(r"\s+", " ", desc).strip()
    features = " ".join(f for f in pd.get("keyFeatures") or [] if isinstance(f, str))
    text = f"{desc} {features}"
    lettings = pd.get("lettings") or {}
    if desc:
        listing.summary = desc[:2000]
    # Advertisers always mention an en-suite, so a full description without one means no en-suite.
    listing.ensuite = bool(_ENSUITE.search(text)) and not (
        _SHARED_BATH.search(text) and not _ENSUITE.search(features))
    if _BILLS.search(text):
        listing.bills_included = True
    if m := _HOUSEMATES.search(text):
        n = m.group(1).lower()
        listing.housemates = int(n) if n.isdigit() else _NUMBER_WORDS[n]
    listing.furnished = lettings.get("furnishType") or listing.furnished
    if (avail := lettings.get("letAvailableDate")) == "Now":
        listing.available_from = date.today()
    listing.raw["deposit"] = lettings.get("deposit")
    listing.detail_fetched = True
    return listing


def enrich(client: Client, listing: Listing) -> Listing:
    return parse_detail(client.get(listing.url).text, listing)


def collect(client: Client, query: SourceQuery, is_known: IsKnown, max_pages: int = 5) -> Iterator[Listing]:
    """Newest-first; stop at the first page whose non-featured listings are all already known."""
    for rooms in (False, True):
        if ("room" if rooms else "whole") not in query.kinds:
            continue
        for page in range(max_pages):
            index = page * PAGE_SIZE
            if index > MAX_INDEX:
                break
            listings, total = parse_search(client.get(search_url(query, rooms, index)).text, rooms)
            yield from listings
            organic = [lst for lst in listings if not lst.featured]
            if not organic or all(is_known(lst.id) for lst in organic) or index + PAGE_SIZE >= total:
                break


def _date(s: str | None) -> date | None:
    d = _datetime(s)
    return d.date() if d else None


def _datetime(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
