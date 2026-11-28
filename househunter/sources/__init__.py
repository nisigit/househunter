import re
from collections.abc import Callable
from dataclasses import dataclass

from househunter.models import Kind

OUTCODE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?)\b(?:\s*\d[A-Z]{2})?\s*$")


@dataclass(frozen=True)
class SourceQuery:
    """Coarse filters pushed down to the source to cut request volume. Exact matching happens later."""
    kinds: frozenset[Kind] = frozenset({"whole", "room"})
    max_price_pcm: int | None = None  # whole properties
    min_bedrooms: int | None = None
    max_bedrooms: int | None = None
    room_max_price_pcm: int | None = None


IsKnown = Callable[[str], bool]  # listing id -> already stored?


def outcode_from(address: str | None) -> str | None:
    if not address:
        return None
    m = OUTCODE.search(address.upper().strip())
    return m.group(1) if m else None
