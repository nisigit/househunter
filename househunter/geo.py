import math
from functools import cache
from pathlib import Path
import json

EARTH_RADIUS_M = 6_371_000
STATIONS_PATH = Path(__file__).resolve().parent.parent / "data" / "stations.json"


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def point_in_polygon(lat: float, lng: float, ring: list[list[float]]) -> bool:
    """Ray casting. `ring` is GeoJSON order: [[lng, lat], ...]."""
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat) and lng < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def distance_to_ring_m(lat: float, lng: float, ring: list[list[float]]) -> float:
    """Shortest distance from a point to a polygon's edge (GeoJSON order), on a local flat projection."""
    k = math.cos(math.radians(lat))
    to_xy = lambda p: ((p[0] - lng) * k, p[1] - lat)  # degrees, x scaled to match y at this latitude
    best = math.inf
    for a, b in zip(ring, ring[1:] + ring[:1]):
        (ax, ay), (bx, by) = to_xy(a), to_xy(b)
        dx, dy = bx - ax, by - ay
        t = 0.0 if dx == dy == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / (dx * dx + dy * dy)))
        best = min(best, math.hypot(ax + t * dx, ay + t * dy))
    return math.radians(best) * EARTH_RADIUS_M


@cache
def stations() -> list[dict]:
    return json.loads(STATIONS_PATH.read_text())


def nearest_station(lat: float, lng: float, modes: frozenset[str] | None = None) -> tuple[dict, float]:
    """Nearest station by straight-line distance, optionally restricted to stations serving `modes`."""
    candidates = [s for s in stations() if not modes or modes & set(s["modes"])]
    best = min(candidates, key=lambda s: haversine_m(lat, lng, s["lat"], s["lng"]))
    return best, haversine_m(lat, lng, best["lat"], best["lng"])
