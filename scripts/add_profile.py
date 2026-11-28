"""Create or update search profiles in the database, interactively.

    DATABASE_URL=... uv run python scripts/add_profile.py

Criteria live only in the database, never in the repo. Re-running with an existing profile name
edits that profile, offering its current values as defaults.
"""

import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from psycopg.types.json import Jsonb

from househunter import db
from househunter.geo import stations
from househunter.matching import Criteria

MODES = sorted({m for s in stations() for m in s["modes"]})
OUTCODE = re.compile(r"^[A-Z]{1,2}\d[A-Z\d]?$")
DEFAULT_RADIUS_M = 1500


def ask(prompt, default=None, cast=str, optional=False):
    if default not in (None, ""):
        hint = f" [{default}]"
    else:
        hint = " (Enter to skip)" if optional else ""
    while True:
        raw = input(f"  {prompt}{hint}: ").strip()
        if raw == "-" and optional:
            return None
        if not raw:
            if default not in (None, ""):
                raw = str(default)
            elif optional:
                return None
            else:
                print("    required")
                continue
        try:
            return cast(raw)
        except ValueError as e:
            print(f"    {e}")


def yes(prompt, default=False) -> bool:
    raw = input(f"  {prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not raw else raw.startswith("y")


def find_station(name: str) -> dict:
    n = name.strip().lower()
    for test in (lambda s: s == n, lambda s: s.startswith(n), lambda s: n in s):
        hits = [s for s in stations() if test(s["name"].lower())]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise ValueError(f"'{name}' could be {', '.join(s['name'] for s in hits[:8])}: be more specific")
    raise ValueError(f"no TfL station called '{name}'")


def parse_circles(raw: str) -> list[dict]:
    """'Dalston Junction:1500, Clapham North' -> circle areas (radius defaults to 1500m)."""
    areas = []
    for item in filter(None, (i.strip() for i in raw.split(","))):
        name, _, radius = item.partition(":")
        st = find_station(name)
        r = int(radius) if radius.strip() else DEFAULT_RADIUS_M
        areas.append({"center": [st["lng"], st["lat"]], "radius_m": r,
                      "label": f"{r / 1000:g}km around {st['name']}"})
    return areas


def parse_outcodes(raw: str) -> list[str]:
    codes = [c.strip().upper() for c in raw.split(",") if c.strip()]
    bad = [c for c in codes if not OUTCODE.match(c)]
    if bad:
        raise ValueError(f"not outcodes: {', '.join(bad)} (want e.g. E8, N16, SW9)")
    return codes


def parse_modes(raw: str) -> list[str]:
    modes = [m.strip().lower() for m in raw.split(",") if m.strip()]
    bad = [m for m in modes if m not in MODES]
    if bad:
        raise ValueError(f"unknown mode(s) {', '.join(bad)}; choose from {', '.join(MODES)}")
    return modes


POSTCODE = re.compile(r"^[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}$")


def locate(raw: str) -> tuple[float, float, str]:
    """A full postcode (looked up on postcodes.io) or a TfL station name -> (lat, lng, display name)."""
    text = raw.strip()
    if POSTCODE.match(text.upper()):
        try:
            r = httpx.get(f"https://api.postcodes.io/postcodes/{text.replace(' ', '')}", timeout=15)
        except httpx.HTTPError:
            raise ValueError("couldn't reach postcodes.io; try a station name instead")
        if r.status_code == 404:
            raise ValueError(f"'{text}' isn't a known postcode")
        res = r.json()["result"]
        return res["latitude"], res["longitude"], res["postcode"]
    st = find_station(text)
    return st["lat"], st["lng"], st["name"]


def hhmm(raw: str) -> str:
    m = re.fullmatch(r"(\d{1,2})[:.]?(\d{2})", raw.strip())
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise ValueError("use 24-hour time, e.g. 09:00")
    return f"{int(m[1]):02d}:{m[2]}"


def prompt_commutes(old: list[dict]) -> list[dict]:
    print("\n  Places you travel to (work, college, a friend's…). TfL checks the public transport time from")
    print("  each match, for arriving by your chosen time on a weekday.")
    if old:
        for d in old:
            limit = f"max {d['max_minutes']} min" if d.get("max_minutes") else "shown only"
            print(f"    current: {d['label']}, arrive by {d.get('arrive_by', '09:00')}, {limit}")
        if yes("Keep these places?", True):
            return old
    out = []
    while True:
        label = ask("Place name, e.g. 'Work'", optional=True)
        if not label:
            return out
        lat, lng, where = ask("Its postcode or nearest station", cast=locate)
        print(f"    found: {where}")
        max_minutes = ask("Max journey time in minutes (Enter = just show the time)", cast=int, optional=True)
        arrive_by = ask("Arrive by (24-hour)", "09:00", hhmm)
        out.append({"label": label, "lat": round(lat, 6), "lng": round(lng, 6), "max_minutes": max_minutes,
                    "arrive_by": arrive_by})
        print("    added. Another place, or Enter to finish:")


def kinds_of(raw: str) -> list[str]:
    choice = {"room": ["room"], "whole": ["whole"], "both": ["whole", "room"]}.get(raw.lower())
    if not choice:
        raise ValueError("type room, whole or both")
    return choice


def prompt_profile(old: dict, old_email: str | None) -> tuple[str | None, dict]:
    email = ask("Email to send matches to", old_email, optional=True)
    old_kind = {("room",): "room", ("whole",): "whole"}.get(tuple(old.get("kinds", [])), "both" if old else None)
    kinds = ask("Looking for: room (in a flatshare), whole (studio/flat/house) or both", old_kind, kinds_of)
    if kinds == ["whole", "room"]:
        print("    note: one price cap then covers both a whole flat and a single room; separate profiles are usually better")
    c: dict = {"kinds": kinds}
    per = "per room, " if kinds == ["room"] else ""
    c["max_price_pcm"] = ask(f"Max rent (£ {per}per month)", old.get("max_price_pcm"), int)
    c["min_price_pcm"] = ask("Min rent (£ per month, filters out junk)", old.get("min_price_pcm"), int, optional=True)

    if "whole" in kinds:
        c["min_bedrooms"] = ask("Min bedrooms (0 = studio)", old.get("min_bedrooms", 0), int)
        c["max_bedrooms"] = ask("Max bedrooms", old.get("max_bedrooms"), int, optional=True)
    if "room" in kinds:
        c["ensuite_only"] = yes("En-suite rooms only?", old.get("ensuite_only", False))
        c["max_sharers"] = ask("Max other people sharing, once every room is let", old.get("max_sharers"), int,
                               optional=True)
        c["bills_included"] = True if yes("Require bills included?", bool(old.get("bills_included"))) else None

    print("\n  Areas: a listing matches if it's in ANY of these. Leave both blank for anywhere in London.")
    old_circles = [a for a in old.get("areas", []) if a.get("center")]
    old_outcodes = next((a["outcodes"] for a in old.get("areas", []) if a.get("outcodes")), None)
    if old_circles:
        print(f"    current circles: {'; '.join(a.get('label') or str(a['center']) for a in old_circles)}")
    circles_raw = input(f"  Circles around stations, e.g. 'Dalston Junction:1500, Clapham North' "
                        f"(metres, default {DEFAULT_RADIUS_M})"
                        f"{' [Enter keeps current, - clears]' if old_circles else ' (Enter to skip)'}: ").strip()
    if circles_raw == "-":
        circles = []
    elif circles_raw:
        while True:
            try:
                circles = parse_circles(circles_raw)
                break
            except ValueError as e:
                print(f"    {e}")
                circles_raw = input("  Circles again: ").strip()
    else:
        circles = old_circles
    outcodes = ask("Postcode districts, e.g. 'E8, N16, SW9'", ", ".join(old_outcodes or []) or None,
                   parse_outcodes, optional=True)
    c["areas"] = circles + ([{"outcodes": outcodes}] if outcodes else [])

    c["max_station_m"] = ask("Max straight-line distance to the nearest TfL station (metres; 800 ≈ 10 min walk)",
                             old.get("max_station_m"), int, optional=True)
    if c["max_station_m"]:
        c["station_modes"] = ask(f"Only count these modes ({', '.join(MODES)}; Enter = any)",
                                 ", ".join(old.get("station_modes") or []) or None, parse_modes, optional=True)
    c["commutes"] = [{k: v for k, v in d.items() if v is not None} for d in prompt_commutes(old.get("commutes", []))]
    avail = ask("Must be available by (YYYY-MM-DD)", old.get("available_by"), date.fromisoformat, optional=True)
    c["available_by"] = avail.isoformat() if avail else None

    c = {k: v for k, v in c.items() if v not in (None, False, [])}
    Criteria.from_dict(c)  # validates field names and shapes
    return email, c


def summarise(c: dict) -> list[str]:
    lines = [f"kinds: {', '.join(c['kinds'])}",
             f"rent: £{c.get('min_price_pcm', 0)}–£{c['max_price_pcm']} pcm"]
    if "min_bedrooms" in c or "max_bedrooms" in c:
        lines.append(f"bedrooms: {c.get('min_bedrooms', 0)}–{c.get('max_bedrooms', 'any')} (0 = studio)")
    for key, label in (("ensuite_only", "en-suite only"), ("bills_included", "bills included")):
        if c.get(key):
            lines.append(label)
    if "max_sharers" in c:
        lines.append(f"max sharers: {c['max_sharers']}")
    for a in c.get("areas", []):
        lines.append(f"area: {a.get('label') or 'outcodes ' + ', '.join(a['outcodes'])}")
    if "max_station_m" in c:
        lines.append(f"station within {c['max_station_m']}m ({', '.join(c.get('station_modes', [])) or 'any mode'})")
    if "available_by" in c:
        lines.append(f"available by {c['available_by']}")
    for d in c.get("commutes", []):
        limit = f"at most {d['max_minutes']} min" if d.get("max_minutes") else "time shown, no limit"
        lines.append(f"commute to {d['label']}: {limit}, arriving by {d.get('arrive_by', '09:00')}")
    return lines


def main() -> int:
    conn = db.connect()
    while True:
        existing = {p["name"]: p for p in conn.execute("select * from profiles order by id")}
        if existing:
            print("\n  Saved profiles: " + ", ".join(
                f"{n}{'' if p['active'] else ' (paused)'}" for n, p in existing.items()))
        print()
        name = ask("Profile name, e.g. 'Rooms' or 'Flats' (an existing name edits it)")
        old = existing.get(name)
        email, criteria = prompt_profile(old["criteria"] if old else {}, old["email"] if old else None)

        print(f"\n  {name}:")
        for line in summarise(criteria):
            print(f"    · {line}")
        if yes("Save this profile?", True):
            if old:
                conn.execute("update profiles set email = %s, criteria = %s, active = true, updated_at = now() "
                             "where id = %s",
                             (email, Jsonb(criteria), old["id"]))
            else:
                conn.execute("insert into profiles (name, email, criteria) values (%s, %s, %s)",
                             (name, email, Jsonb(criteria)))
            print(f"  ✓ saved '{name}'")
        if not yes("\nAdd or edit another profile?"):
            return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print()
        sys.exit(130)
