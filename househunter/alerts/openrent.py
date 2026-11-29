"""OpenRent saved-search alert emails ("New properties found for your search: …").

Each card, as of late 2026 (in both the HTML and plain-text parts, desktop and mobile copies):

    [photo, links to https://www.openrent.co.uk/<id>]
    2 Bed Flat, Example Street, E8 - £1,950           "Studio Flat, …", "Room in a Shared House, …"
    View Property →

followed by a footer restating the saved search ("Price: £1000 - £2000 / month"), which is never a listing's
price. OpenRent rents are monthly. Anything missing is left as None, so matching flags it.
"""

import re
from datetime import datetime

from househunter.alerts.cards import Card, Message, bedrooms, cards, prices
from househunter.models import Listing
from househunter.sources import outcode_from

SOURCE = "openrent"
BASE = "https://www.openrent.co.uk"
# Alerts come from searchalert-donotreply@openrent.co.uk. OpenRent also sends from user.openrent.com, but that's
# messages from landlords, not alerts, so it's left out.
SENDER_DOMAINS = ("openrent.co.uk",)

_ID = re.compile(r"^https?://(?:www\.)?openrent\.co\.uk/(?:property-to-rent/(?:[^/?#\s]+/)+)?(\d{5,9})(?:[/?#]|$)",
                 re.I)
_IMAGE = re.compile(r"^https?://imagescdn\.openrent\.co\.uk/", re.I)  # staticcdn.openrent.co.uk is logos and icons
_STOP = re.compile(r"Your saved search criteria|Properties not suitable|Update Saved Search|Kind Regards", re.I)
_CARD = re.compile(r"^(?P<what>[^,£]+?),\s*(?P<address>.+?)\s+[-–—]\s+(?P<price>£.*)$")
_ROOM = re.compile(r"\broom\b", re.I)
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
    what = address = price = None
    for line in card.text:
        if (m := _CARD.match(line)) and (found := prices(m.group("price"))):
            what, address, price = m.group("what").strip(), m.group("address").strip(" ,"), found[0]
            break
    if price is None:  # another layout: take the parts wherever they are
        lines = card.text + card.lead
        price = next((p for line in lines if not re.match(r"^price\s*:", line, re.I) for p in prices(line)), None)
        what = next((line for line in lines if bedrooms(line) is not None or _ROOM.search(line)), None)
        address = next((line.strip(" ,") for line in lines if "£" not in line and outcode_from(line)), None)
    if price is None:
        return None
    is_room = bool(what and _ROOM.search(what))
    beds = bedrooms(what) if what and not is_room else None
    ptype = _TYPE.sub("", what).strip() if what and not is_room else None
    return Listing(
        source=SOURCE,
        source_id=card.listing_id,
        url=f"{BASE}/{card.listing_id}",
        kind="room" if is_room else "whole",
        title=what or "Property",
        price_amount=price.amount,
        price_period=price.period or "pcm",
        address=address,
        outcode=outcode_from(address),
        bedrooms=beds,
        property_type="room" if is_room else (ptype or None),
        image_url=card.image,
        listed_at=sent_at,
        raw={"via": "email"},
    )
