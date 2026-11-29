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

from househunter.alerts.cards import Bodies, Card, bedrooms, parse_cards, prices, without_bedrooms
from househunter.models import Listing
from househunter.sources import outcode_from

SOURCE = "zoopla"
BASE = "https://www.zoopla.co.uk"
SENDER_DOMAINS = ("zoopla.co.uk",)  # alerts: propertyalerts@comms.zoopla.co.uk, propertyalerts@comms-2.zoopla.co.uk
ALERT_SENDER = re.compile(r"alert")  # alert addresses' local part; other mail from the domain may list nothing

_ID = re.compile(r"^https?://(?:www\.)?zoopla\.co\.uk/to-rent/details/(\d{5,10})(?:[/?#]|$)", re.I)
_IMAGE = re.compile(r"^https?://lid\.zoocdn\.com/", re.I)  # listing photos; st.zoocdn.com is agent logos
_STOP = re.compile(r"^(View all matching|Similar properties|Stay in the know|Email preferences|Unsubscribe|©)", re.I)
_HEADLINE = re.compile(r"^(?P<what>.*?\b(?:bed|bedroom|studio|room|property|flat|house)s?\b.*?)\s+to (?:rent|let)\b",
                       re.I)
_REDUCED = re.compile(r"^(?:reduced|price reduced|was)\b", re.I)
_AGENT_REF = re.compile(r"^([a-z]{2,6}\d{4,}),\s*", re.I)  # the letting agent's own reference
_ROOM = re.compile(r"\broom\b|\bshare\b|\bhouse ?share\b|\bflat ?share\b", re.I)


def listing_id(url: str) -> str | None:
    m = _ID.match(url)
    return m.group(1) if m else None


def parse(body: Bodies, sent_at: datetime | None = None) -> tuple[list[Listing], int]:
    """(listings, cards skipped because no price could be read)."""
    return parse_cards(body, listing_id, lambda src: bool(_IMAGE.match(src)), _STOP,
                       lambda card: parse_card(card, sent_at))


def parse_card(card: Card, sent_at: datetime | None) -> Listing | None:
    lines = card.text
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
    period = price.period or ("pw" if price.pence else "pcm")  # a bare "£450.00" is Zoopla's weekly figure

    headline = _HEADLINE.match(lines[headline_at]).group("what").strip() if headline_at is not None else None
    address, agent_ref = _address(lines, headline_at)
    is_room = bool(headline and _ROOM.search(headline) and not re.search(r"\d+\s*bed", headline, re.I))
    beds = bedrooms(headline) if headline else None
    ptype = without_bedrooms(headline) if headline else ""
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
        # agent_ref: the letting agent's reference, which the same flat keeps on other sites.
        raw={"via": "email", "reduced": reduced} | ({"agent_ref": agent_ref} if agent_ref else {}),
    )


def _address(lines: list[str], headline_at: int | None) -> tuple[str | None, str | None]:
    """(address, agent reference): the line after the headline, else any line ending in a postcode district.
    Some agents put their reference first: "abcd0012345, Example Street, E8"."""
    def usable(line: str) -> bool:
        line = _AGENT_REF.sub("", line).strip(" ,")
        return bool(line) and not ("£" in line or len(line) > 120
                                   or re.match(r"^(view|call|tel|reduced|new)\b", line, re.I))

    after = lines[headline_at + 1:headline_at + 2] if headline_at is not None else []
    line = next((x for x in after if usable(x)), None) or next(
        (x for x in lines if usable(x) and outcode_from(_AGENT_REF.sub("", x))), None)
    if line is None:
        return None, None
    ref = m.group(1) if (m := _AGENT_REF.match(line)) else None
    return _AGENT_REF.sub("", line).strip(" ,"), ref
