"""Build data/stations.json from the TfL StopPoint API.

One entry per physical station, merging the same station across modes
(e.g. Stratford appears under tube, overground, DLR and Elizabeth line).
Usage: uv run python scripts/build_stations.py
"""

import json
import re
import time
from pathlib import Path

import httpx

from househunter.geo import haversine_m

MODES = ["tube", "overground", "dlr", "elizabeth-line", "tram"]
STATION_TYPES = {"NaptanMetroStation", "NaptanRailStation"}
MERGE_RADIUS_M = 400
OUT = Path(__file__).resolve().parent.parent / "data" / "stations.json"

_SUFFIX = re.compile(
    r"[\s-]+(Underground|Rail|DLR|Tram Stop|Tram|\(London\)|Station|Stop|ELL|\(H&C Line\)|\(Dist&Picc Line\)|\(Circle Line\))",
    re.I,
)


def base_name(name: str) -> str:
    prev = None
    while prev != name:
        prev, name = name, _SUFFIX.sub("", name).strip()
    return name


def fetch_mode(client: httpx.Client, mode: str) -> list[dict]:
    for attempt in range(3):
        r = client.get(f"https://api.tfl.gov.uk/StopPoint/Mode/{mode}", timeout=120)
        if r.status_code == 200:
            return [s for s in r.json()["stopPoints"] if s["stopType"] in STATION_TYPES]
        time.sleep(5 * (attempt + 1))
    r.raise_for_status()
    return []


def main() -> None:
    stations: list[dict] = []
    with httpx.Client() as client:
        for mode in MODES:
            for sp in fetch_mode(client, mode):
                name = base_name(sp["commonName"])
                match = next(
                    (s for s in stations
                     if s["name"] == name and haversine_m(s["lat"], s["lng"], sp["lat"], sp["lon"]) < MERGE_RADIUS_M),
                    None,
                )
                if match:
                    match["modes"] = sorted(set(match["modes"]) | {mode})
                else:
                    stations.append({"name": name, "lat": round(sp["lat"], 6), "lng": round(sp["lon"], 6),
                                     "modes": [mode]})
            time.sleep(1)
    stations.sort(key=lambda s: s["name"])
    OUT.write_text(json.dumps(stations, indent=0, ensure_ascii=False) + "\n")
    print(f"wrote {len(stations)} stations to {OUT}")


if __name__ == "__main__":
    main()
