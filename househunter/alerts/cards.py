"""Split an alert email into listing cards, whatever its exact layout.

Links are matched on the listing id they carry, so a card can be found by any of its links: photo, title or
"View property". In HTML, a card is the largest element around the listing's first link that holds no other
listing's links and none of the email's footer: wherever the details sit around the link (above, inside or
below), they stay with their own listing. In plain text, a card runs from its first link to the next card's;
if the details look like they sit above the links instead, the text is not guessed at and yields no cards.
A card that can't be read is skipped (and an alert with none fails the run), never given another's details.

Click-tracking wrappers are unwrapped only when the real link is embedded in them (a query parameter, a
percent-encoded or base64 path segment, or a Mailgun-style zlib token). Opaque trackers are never followed:
that would register clicks, could hit a wrapped unsubscribe link, and their targets block GitHub's runners.
"""

import base64
import binascii
import html
import re
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from email.message import EmailMessage
from urllib.parse import parse_qsl, unquote, urlsplit

from selectolax.lexbor import LexborHTMLParser, LexborNode

from househunter.models import Listing

IdFromUrl = Callable[[str], str | None]

_URL = re.compile(r"""https?://[^\s<>()"']+""")
_INVISIBLE = re.compile(r"<!--.*?-->|<(script|style|head|title)\b.*?</\1\s*>", re.I | re.S)
_BLOCK = re.compile(r"<br\s*/?>|</?(?:p|div|tr|td|th|li|ul|ol|h[1-6]|table|tbody|center|section)\b[^>]*>", re.I)
_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"[ \t\r\f\v\xa0​‌‍﻿]+")
_EMBEDDED = re.compile(r"https?(?::|%3A)(?:/|%2F){2}[^\s\"'<>]+", re.I)
_MONEY = re.compile(r"£\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d{1,2})?(?:\s*(pcm|pw|pa|p/w|p\.c\.m\.|per (?:calendar )?month|"
                    r"per week|per annum|per year|a month|a week|a year|/\s?month|/\s?week|monthly|weekly)"
                    r"(?![a-z]))?",  # a whole word: "£1,950 parking" has no unit, not "pa"
                    re.I)
# No rent is this high: a figure above it is a misread (or a sale price), and stored it could overflow
# price_pcm, failing every poll on the same mail.
_MAX_AMOUNT = 1_000_000
_PERIODS = {"pcm": "pcm", "p.c.m.": "pcm", "monthly": "pcm", "pw": "pw", "p/w": "pw", "weekly": "pw", "pa": "pa"}


@dataclass
class Card:
    listing_id: str
    text: list[str]  # the card's visible lines
    image: str | None


@dataclass
class Bodies:
    """A message's text: the HTML and plain-text parts (each None if absent)."""
    html: str | None
    plain: str | None


def bodies(msg: EmailMessage) -> Bodies:
    """The message's HTML and plain-text bodies (parts joined), ignoring attachments."""
    parts: dict[str, list[str]] = {"text/html": [], "text/plain": []}
    for part in msg.walk():
        kind = part.get_content_type()
        if kind not in parts or part.is_attachment():
            continue
        try:
            parts[kind].append(part.get_content())
        except (LookupError, UnicodeError):  # unknown or wrong charset: decode what we can
            payload = part.get_payload(decode=True) or b""
            parts[kind].append(payload.decode("utf-8", errors="replace"))
    return Bodies("\n".join(parts["text/html"]) or None, "\n".join(parts["text/plain"]) or None)


def unwrap(url: str, depth: int = 0) -> str:
    """The destination embedded in a click-tracking link, or the link itself."""
    if depth > 3:
        return url
    url = html.unescape(url).strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    for _, value in parse_qsl(parts.query):
        if _EMBEDDED.match(value.strip()):
            return unwrap(value.strip(), depth + 1)
    if m := _EMBEDDED.search(parts.path):
        return unwrap(unquote(m.group(0)), depth + 1)
    for segment in parts.path.split("/"):
        if inner := _decode_segment(segment):
            return unwrap(inner, depth + 1)
    return url


def _decode_segment(segment: str) -> str | None:
    """A URL hidden in one path segment: base64 of the URL itself, or zlib-compressed base64 (Mailgun)."""
    if len(segment) < 12 or not re.fullmatch(r"[A-Za-z0-9_\-+=]+", segment):
        return None
    try:
        raw = base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    except (binascii.Error, ValueError):
        return None
    if segment.startswith("eJ"):  # zlib header 0x78 0x9c, base64-encoded
        try:
            raw = zlib.decompressobj().decompress(raw, 8192)  # bounded: a link is never this long
        except zlib.error:
            return None
    text = raw.decode("utf-8", errors="ignore")
    if _EMBEDDED.match(text):
        return text
    for key, value in parse_qsl(text):  # e.g. "l=https%3A%2F%2F...&r=..." or "url=..."
        if key.lower() in ("l", "u", "url", "link", "target", "redirect", "dest") and _EMBEDDED.match(value):
            return value
    m = _EMBEDDED.search(text)  # e.g. a JSON object
    return unquote(m.group(0)) if m else None


def listing_id(url: str, id_from_url: IdFromUrl) -> str | None:
    return id_from_url(html.unescape(url).strip()) or id_from_url(unwrap(url))


def visible_lines(fragment: str, is_html: bool) -> list[str]:
    if is_html:
        text = _INVISIBLE.sub(" ", fragment)
        text = _BLOCK.sub("\n", text)
        text = html.unescape(_TAG.sub(" ", text))
    else:
        text = re.sub(r"\(?\s*" + _URL.pattern + r"\s*\)?", "\n", fragment)  # "Title ( https://… )" -> "Title"
    lines = (_SPACE.sub(" ", line).strip(" |*-_=") for line in text.split("\n"))
    return [line for line in lines if line and not re.fullmatch(r"[()\s]*", line)]


def cards(body: Bodies, id_from_url: IdFromUrl, image_ok: Callable[[str], bool] = lambda _: False,
          stop: re.Pattern | None = None) -> list[Card]:
    """Cards from the HTML body, or from the plain-text body if the HTML has none."""
    if body.html:
        found = _html_cards(_INVISIBLE.sub(" ", body.html), id_from_url, image_ok, stop)
        if found:
            return found
    if body.plain:
        return _plain_cards(body.plain, id_from_url, stop)
    return []


def _html_cards(doc: str, id_from_url: IdFromUrl, image_ok, stop) -> list[Card]:
    ids: dict[str, str | None] = {}  # href -> listing id, unwrapped once per email

    def id_of(a: LexborNode) -> str | None:
        href = a.attributes.get("href") or ""
        if href not in ids:
            ids[href] = listing_id(href, id_from_url)
        return ids[href]

    def ids_in(node: LexborNode) -> set[str]:
        return {lid for a in node.css("a[href]") if (lid := id_of(a))}

    firsts: dict[str, LexborNode] = {}
    for a in LexborHTMLParser(doc).css("a[href]"):  # document order
        if lid := id_of(a):
            firsts.setdefault(lid, a)
    out = []
    for lid, card in firsts.items():
        while (parent := card.parent) is not None and parent.tag not in ("body", "html", "-undef"):
            if ids_in(parent) - {lid} or (stop and any(stop.search(x) for x in visible_lines(parent.html, True))):
                break
            card = parent
        image = next((src for img in card.css("img[src]")
                      if image_ok(src := html.unescape(img.attributes.get("src") or ""))), None)
        out.append(Card(lid, _until(visible_lines(card.html, True), stop), image))
    return out


def _plain_cards(doc: str, id_from_url: IdFromUrl, stop) -> list[Card]:
    hits = [(m.start(), m.end(), lid) for m in _URL.finditer(doc) if (lid := listing_id(m.group(0), id_from_url))]
    first: dict[str, int] = {}
    for start, _, lid in hits:
        first.setdefault(lid, start)
    order = sorted(first, key=first.get)
    if not order:
        return []
    following = [first[lid] for lid in order[1:]] + [len(doc)]
    head_end = max(e for s, e, lid in hits if lid == order[0] and s < following[0])
    has_price = lambda text: any(prices(line) for line in visible_lines(text, False))
    if not has_price(doc[first[order[0]]:head_end]) and has_price(doc[:first[order[0]]]):
        return []  # details above the links? then "first link to next card" would mix listings up
    return [Card(lid, _until(visible_lines(doc[first[lid]:following[i]], False), stop), None)
            for i, lid in enumerate(order)]


def _until(lines: list[str], stop: re.Pattern | None) -> list[str]:
    """Lines before the email's footer (e.g. "Your saved search criteria"), so the last card ends there."""
    if stop is None:
        return lines
    for i, line in enumerate(lines):
        if stop.search(line):
            return lines[:i]
    return lines


# ── Field helpers shared by the parsers ─────────────────────────────────────

@dataclass
class Price:
    amount: float
    period: str | None  # None: no unit shown
    pence: bool = False  # shown with pence ("£450.00"), the mark of a converted weekly figure


def prices(line: str) -> list[Price]:
    out = []
    for m in _MONEY.finditer(line):
        amount = float(m.group(1).replace(",", "") + (m.group(2) or ""))
        if amount >= _MAX_AMOUNT:
            continue
        unit = (m.group(3) or "").lower().replace(" ", "")
        if not unit:
            period = None
        elif unit in _PERIODS:
            period = _PERIODS[unit]
        elif "month" in unit:
            period = "pcm"
        elif "week" in unit:
            period = "pw"
        else:
            period = "pa"
        out.append(Price(amount, period, m.group(2) is not None))
    return out


def parse_cards(body: Bodies, id_from_url: IdFromUrl, image_ok: Callable[[str], bool], stop: re.Pattern,
                parse_card: Callable[[Card], Listing | None]) -> tuple[list[Listing], int]:
    """(listings, cards skipped because parse_card found no price)."""
    found, skipped = [], 0
    for card in cards(body, id_from_url, image_ok, stop):
        if lst := parse_card(card):
            found.append(lst)
        else:
            skipped += 1
    return found, skipped


def without_bedrooms(text: str) -> str:
    """"4 bed terraced" -> "terraced", "2 Bed Flat" -> "Flat"."""
    return re.sub(r"^(?:\d{1,2}|[a-z]+)[\s-]*bed(?:room)?s?\s*", "", text, flags=re.I).strip()


_NUMBER_WORDS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten".split())}
_BEDS = re.compile(r"\b(\d{1,2}|" + "|".join(_NUMBER_WORDS) + r")[\s-]*bed(?:room)?s?\b", re.I)


def bedrooms(text: str) -> int | None:
    """"2 bed", "Two bedroom", "Studio" (0). None if not stated."""
    if m := _BEDS.search(text):
        n = m.group(1).lower()
        return int(n) if n.isdigit() else _NUMBER_WORDS[n]
    if re.search(r"\bstudio\b", text, re.I):
        return 0
    return None
