"""Zoopla saved-search alert emails ("New listings: …", "Price reduced: …").

Each card, as of late 2026 (HTML part; the plain-text part carries no listing links):

    [photo, links to /to-rent/details/<id>/]
    £1,950 pcm (£450 pw)          or a weekly price alone, with no unit: "£450.00"
    Reduced by £25 pw             price-reduced alerts only
    2 bed flat to rent            "Studio to rent", "4 bed terraced to rent", "Room to rent"
    Example Street, London E8     sometimes after an agent reference: "abcd0012345, Example Street, E8"
    View property details

Anything missing is left as None, so matching flags it rather than rejecting the listing.
"""

import re
from datetime import datetime

from househunter.alerts.cards import Card, Message, bedrooms, cards, prices
from househunter.models import Listing
from househunter.sources import outcode_from

SOURCE = "zoopla"
BASE = "https://www.zoopla.co.uk"
SENDER_DOMAINS = ("zoopla.co.uk",)  # alerts: propertyalerts@comms.zoopla.co.uk, propertyalerts@comms-2.zoopla.co.uk

_ID = re.compile(r"^https?://(?:www\.)?zoopla\.co\.uk/to-rent/details/(\d{5,10})(?:[/?#]|$)", re.I)
_IMAGE = re.compile(r"^https?://lid\.zoocdn\.com/", re.I)  # listing photos; st.zoocdn.com is agent logos
_STOP = re.compile(r"^(View all matching|Similar properties|Stay in the know|Email preferences|Unsubscribe|©)", re.I)
_HEADLINE = re.compile(r"^(?P<what>.*?\b(?:bed|bedroom|studio|room|property|flat|house)s?\b.*?)\s+to (?:rent|let)\b",
                       re.I)
_REDUCED = re.compile(r"^(?:reduced|price reduced|was)\b", re.I)
_AGENT_REF = re.compile(r"^[a-z]{2,6}\d{4,},\s*", re.I)
_ROOM = re.compile(r"\broom\b|\bshare\b|\bhouse ?share\b|\bflat ?share\b", re.I)
_TYPE = re.compile(r"^(?:\d{1,2}|[a-z]+)[\s-]*bed(?:room)?s?\s*", re.I)


def listing_id(url: str) -> str | None:
    m = _ID.match(url)
    return m.group(1) if m else None


def parse(body: Message, sent_at: datetime | None = None) -> tuple[list[Listing], int]:
    """(listings, cards skipped because no price could be read)."""
    found, skipped = [], 0
    for card in cards(body, listing_id, lambda src: bool(_IMAGE.match(src)), _STOP):
        if lst := parse_card(card, sent_at):
            found.append(lst)
        else:
            skipped += 1
    return found, skipped


def parse_card(card: Card, sent_at: datetime | None) -> Listing | None:
    # Details normally follow the card's first link; fall back to the text just above it.
    lines = card.text if any(prices(line) for line in card.text) else card.lead + card.text
    price = None
    reduced = False
    headline_at = None
    for i, line in enumerate(lines):
        if _REDUCED.match(line):
            reduced = True
            continue
        if price is None and (found := prices(line)):
            price = found[0]
        if headline_at is None and _HEADLINE.match(line) and "£" not in line:
            headline_at = i
    if price is None:
        return None
    period = price.period or ("pw" if price.amount % 1 else "pcm")  # a bare "£450.38" is Zoopla's weekly figure

    headline = _HEADLINE.match(lines[headline_at]).group("what").strip() if headline_at is not None else None
    address = _address(lines, headline_at)
    is_room = bool(headline and _ROOM.search(headline) and not re.search(r"\d+\s*bed", headline, re.I))
    beds = bedrooms(headline) if headline else None
    ptype = _TYPE.sub("", headline).strip() if headline else ""
    if beds == 0:
        ptype = re.sub(r"\bstudio\b", "", ptype, flags=re.I).strip() or "studio"
    return Listing(
        source=SOURCE,
        source_id=card.listing_id,
        url=f"{BASE}/to-rent/details/{card.listing_id}/",
        kind="room" if is_room else "whole",
        title=(headline[:1].upper() + headline[1:]) if headline else "Property",
        price_amount=price.amount,
        price_period=period,
        address=address,
        outcode=outcode_from(address),
        bedrooms=None if is_room else beds,
        property_type=(ptype or None) if not is_room else "room",
        image_url=card.image,
        listed_at=None if reduced else sent_at,
        raw={"via": "email", "reduced": reduced},
    )


def _address(lines: list[str], headline_at: int | None) -> str | None:
    """The line after the headline, else any line ending in a postcode district."""
    def clean(line: str) -> str | None:
        line = _AGENT_REF.sub("", line).strip(" ,")
        bad = "£" in line or len(line) > 120 or re.match(r"^(view|call|tel|reduced|new)\b", line, re.I)
        return None if bad else line

    if headline_at is not None and headline_at + 1 < len(lines) and (line := clean(lines[headline_at + 1])):
        return line
    return next((c for line in lines if (c := clean(line)) and outcode_from(c)), None)
