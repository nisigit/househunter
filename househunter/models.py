from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal

Kind = Literal["whole", "room"]
Period = Literal["pcm", "pw", "pa", "pd", "pq"]

# Multipliers to a calendar month. Weekly is 52/12, not 4 — the usual UK letting convention.
_TO_PCM: dict[str, float] = {"pcm": 1, "pw": 52 / 12, "pa": 1 / 12, "pd": 365 / 12, "pq": 1 / 3}


def to_pcm(amount: float, period: str) -> int:
    return round(amount * _TO_PCM[period])


@dataclass
class RoomOption:
    """One lettable room in a flatshare ad (an ad can offer several)."""
    price_amount: float
    price_period: Period
    room_type: str | None = None  # "single" | "double"
    ensuite: bool | None = None

    @property
    def price_pcm(self) -> int:
        return to_pcm(self.price_amount, self.price_period)


@dataclass
class Listing:
    source: str
    source_id: str
    url: str
    kind: Kind
    title: str
    price_amount: float
    price_period: Period
    lat: float | None = None
    lng: float | None = None
    location_approx: bool = False  # lat/lng is a postcode district's centre, not the home (email alerts)
    address: str | None = None
    outcode: str | None = None  # e.g. "E8"
    bedrooms: int | None = None  # whole properties: 0 = studio. Rooms: bedrooms in the property, if known.
    bathrooms: int | None = None
    property_type: str | None = None
    # Room-only. None = unknown.
    room_options: list[RoomOption] = field(default_factory=list)
    ensuite: bool | None = None  # True if any room option is en-suite
    housemates: int | None = None  # people currently living there
    total_rooms: int | None = None  # bedrooms in the property, including this one
    bills_included: bool | None = None
    furnished: str | None = None
    available_from: date | None = None
    listed_at: datetime | None = None  # when the source first published it
    image_url: str | None = None
    summary: str | None = None
    agent: str | None = None
    featured: bool = False
    raw: dict = field(default_factory=dict)  # source fields kept for debugging/re-parsing
    detail_fetched: bool = False

    @property
    def id(self) -> str:
        return f"{self.source}:{self.source_id}"

    @property
    def price_pcm(self) -> int:
        return to_pcm(self.price_amount, self.price_period)

    @property
    def max_sharers(self) -> int | None:
        """Other people you'd live with once every room is let. Falls back to current housemates."""
        if self.total_rooms is not None:
            return max(self.total_rooms - 1, 0)
        return self.housemates
