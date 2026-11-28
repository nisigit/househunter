"""SpareRoom: search cards give price/postcode/room count; the detail page adds coords, rooms, housemates."""

import logging
import re
from collections.abc import Iterator
from datetime import date, datetime
from urllib.parse import urlencode

from selectolax.lexbor import LexborHTMLParser

from househunter.http import Client
from househunter.models import Listing, RoomOption
from househunter.sources import IsKnown, SourceQuery

log = logging.getLogger(__name__)

SOURCE = "spareroom"
BASE = "https://www.spareroom.co.uk"
PAGE_SIZE = 10  # plus one featured ad per page

_MONEY = re.compile(r"£\s*([\d,]+(?:\.\d+)?)")
_PERIOD = re.compile(r"\b(pcm|pw)\b")
_LAT = re.compile(r'latitude:\s*"(-?[\d.]+)"')
_LNG = re.compile(r'longitude:\s*"(-?[\d.]+)"')
_ORDINAL = re.compile(r"(\d+)(st|nd|rd|th)")


def detail_url(source_id: str) -> str:
    return f"{BASE}/flatshare/flatshare_detail.pl?flatshare_id={source_id}"


def search_url(query: SourceQuery) -> str:
    params: dict[str, str | int] = {
        "nmsq_mode": "normal", "action": "search", "flatshare_type": "offered",
        "search": "London", "per": "pcm", "sort_by": "days_since_placed", "mode": "list",
    }
    if query.room_max_price_pcm:
        params["max_rent"] = query.room_max_price_pcm
    return f"{BASE}/flatshare/search.pl?{urlencode(params)}"


def parse_search(html: str) -> list[Listing]:
    out = []
    for card in LexborHTMLParser(html).css("li[data-listing-id]"):
        a = card.attributes
        if a.get("data-listing-type") != "offered":
            continue
        amount = _money(a.get("data-listing-ad-headline-rate"))
        period = a.get("data-listing-ad-headline-rate-period")
        if amount is None or period not in ("pcm", "pw"):
            continue
        img = card.css_first("img")
        rooms = a.get("data-listing-rooms-in-property")
        rooms_n = int(rooms) if rooms and rooms.isdigit() else None
        # Whole-property ads quote the full rent as headline and a per-room "normalised" rent.
        per_room = _money(a.get("data-listing-ad-rate-normalised"))
        whole = per_room is not None and per_room < amount
        out.append(Listing(
            source=SOURCE,
            source_id=a["data-listing-id"],
            url=detail_url(a["data-listing-id"]),
            kind="whole" if whole else "room",
            title=(a.get("data-listing-title") or "Room").strip(),
            price_amount=amount,
            price_period=period,
            address=a.get("data-listing-neighbourhood"),
            outcode=(a.get("data-listing-postcode") or "").upper() or None,
            property_type=a.get("data-listing-property-type") or None,
            bedrooms=rooms_n,
            total_rooms=None if whole else rooms_n,
            image_url=_abs(img.attributes.get("src")) if img else None,
            agent=a.get("data-listing-advertiser-role"),
            featured=a.get("data-listing-brand") == "featured",
            raw={"days_old": a.get("data-listing-days-old")},
        ))
    return out


def parse_detail(html: str, listing: Listing) -> Listing:
    """Fill in coords, per-room options and household facts. Mutates and returns `listing`."""
    tree = LexborHTMLParser(html)
    facts: dict[str, str] = {}
    for dl in tree.css("dl.feature-list"):
        for dt, dd in zip(dl.css("dt"), dl.css("dd")):
            key = re.sub(r"\s+", " ", dt.text()).strip()
            val = re.sub(r"\s+", " ", dd.text()).strip()
            # Room rows are "£790 pcm" -> "double (En suite)", or reversed on whole-property ads.
            if _is_rent(key):
                listing.room_options.append(_room_option(key, val))
            elif _is_rent(val) and "room" in key.lower():
                listing.room_options.append(_room_option(val, key))
            else:
                facts.setdefault(key, val)

    if (lat := _LAT.search(html)) and (lng := _LNG.search(html)):
        listing.lat, listing.lng = float(lat.group(1)), float(lng.group(1))
    if listing.room_options and listing.kind == "room":
        cheapest = min(listing.room_options, key=lambda r: r.price_pcm)
        listing.price_amount, listing.price_period = cheapest.price_amount, cheapest.price_period
        known = [r.ensuite for r in listing.room_options if r.ensuite is not None]
        listing.ensuite = any(known) if known else None
    listing.housemates = _int(facts.get("# housemates"))
    if listing.kind == "room":
        listing.total_rooms = _int(facts.get("Total # rooms")) or listing.total_rooms
    listing.bills_included = _yes_no(facts.get("Bills included?"))
    listing.furnished = facts.get("Furnishings") or None
    listing.available_from = _avail(facts.get("Available"))
    if title := tree.css_first("h1"):
        listing.title = title.text(strip=True) or listing.title
    if desc := tree.css_first(".detaildesc, [class*=description]"):
        listing.summary = desc.text(strip=True)[:2000]
    listing.raw["facts"] = facts
    listing.detail_fetched = True
    return listing


def collect(client: Client, query: SourceQuery, is_known: IsKnown, max_pages: int = 5) -> Iterator[Listing]:
    """Search cards only, newest first. Call `enrich` on the ones worth a detail fetch."""
    if "room" not in query.kinds:
        return
    first = client.get(search_url(query))  # redirects to /flatshare/?search_id=…, bound to this session
    results_url = str(first.url)
    html = first.text
    for page in range(max_pages):
        if page:
            html = client.get(f"{results_url.rstrip('&')}&offset={page * PAGE_SIZE}").text
        listings = parse_search(html)
        yield from listings
        organic = [lst for lst in listings if not lst.featured]
        if not organic or all(is_known(lst.id) for lst in organic):
            break


def enrich(client: Client, listing: Listing) -> Listing:
    return parse_detail(client.get(listing.url).text, listing)


def _room_option(price_text: str, type_text: str) -> RoomOption:
    amount = _money(price_text) or 0.0
    period = _PERIOD.search(price_text).group(1)
    t = type_text.lower()
    room_type = "double" if "double" in t else "single" if "single" in t else None
    return RoomOption(amount, period, room_type, ensuite="en suite" in t or "ensuite" in t or "en-suite" in t)


def _is_rent(s: str) -> bool:
    return bool(_MONEY.search(s) and _PERIOD.search(s))


def _money(s: str | None) -> float | None:
    m = _MONEY.search(s or "")
    return float(m.group(1).replace(",", "")) if m else None


def _int(s: str | None) -> int | None:
    m = re.search(r"\d+", s or "")
    return int(m.group()) if m else None


def _yes_no(s: str | None) -> bool | None:
    s = (s or "").strip().lower()
    return True if s.startswith("yes") else False if s.startswith("no") else None


def _avail(s: str | None) -> date | None:
    s = (s or "").strip()
    if not s:
        return None
    if s.lower() == "now":
        return date.today()
    try:
        return datetime.strptime(_ORDINAL.sub(r"\1", s), "%d %b %Y").date()
    except ValueError:
        return None


def _abs(src: str | None) -> str | None:
    if not src:
        return None
    return f"https:{src}" if src.startswith("//") else src
