"""One polling pass: collect new listings from each source, enrich, store, and match against profiles.

    uv run python -m househunter.run                  # needs DATABASE_URL
    uv run python -m househunter.run --dry-run --criteria criteria.local.json
"""

import argparse
import json
import logging
from dataclasses import dataclass
from pathlib import Path

from househunter import db
from househunter.geo import nearest_station
from househunter.http import Blocked, Client
from househunter.matching import Criteria, coarse_match, match
from househunter.models import Listing
from househunter.sources import SourceQuery, rightmove, spareroom

log = logging.getLogger("househunter")

SOURCES = {"rightmove": rightmove, "spareroom": spareroom}


@dataclass
class Profile:
    id: int | None
    name: str
    criteria: Criteria


def combined_query(profiles: list[Profile]) -> SourceQuery:
    """The loosest query that still covers every profile, with flat and room limits kept apart."""
    whole = [p.criteria for p in profiles if "whole" in p.criteria.kinds]
    rooms = [p.criteria for p in profiles if "room" in p.criteria.kinds]
    if not profiles:
        return SourceQuery()

    def loosest(values, pick):
        return None if not values or any(v is None for v in values) else pick(values)

    return SourceQuery(
        kinds=frozenset(k for p in profiles for k in p.criteria.kinds),
        max_price_pcm=loosest([c.max_price_pcm for c in whole], max),
        min_bedrooms=loosest([c.min_bedrooms for c in whole], min),
        max_bedrooms=loosest([c.max_bedrooms for c in whole], max),
        room_max_price_pcm=loosest([c.max_price_pcm for c in rooms], max),
    )


def station_for(lst: Listing) -> tuple[dict | None, float | None]:
    if lst.lat is None or lst.lng is None:
        return None, None
    return nearest_station(lst.lat, lst.lng)


def poll_source(name: str, profiles: list[Profile], conn=None, max_pages: int = 5,
                max_details: int = 40) -> list[tuple[Profile, Listing, list[str]]]:
    """Returns new matches as (profile, listing, unverified criteria)."""
    module = SOURCES[name]
    client = Client()
    known = db.known_ids(conn, name) if conn else set()
    prior = frozenset(known)  # pagination stops on listings known *before* this run
    run_id = db.start_run(conn, name) if conn else None
    seen = new = details = 0
    matches: list[tuple[Profile, Listing, list[str]]] = []
    error = None

    def wants_detail(lst: Listing) -> bool:
        return (not lst.detail_fetched and details < max_details
                and any(coarse_match(lst, p.criteria) for p in profiles))

    def enrich(lst: Listing) -> None:
        nonlocal details
        try:
            module.enrich(client, lst)
            details += 1
        except Blocked:
            raise
        except Exception as e:  # one bad detail page shouldn't sink the run
            log.warning("%s: detail fetch failed: %s", lst.id, e)

    def store_and_match(lst: Listing) -> None:
        station, station_m = station_for(lst)
        if conn:
            db.upsert(conn, lst, station, station_m)
        for p in profiles:
            m = match(lst, p.criteria, station_m)
            if m.ok:
                matches.append((p, lst, m.unverified))
                if conn and p.id is not None:
                    db.record_match(conn, p.id, lst.id, m.unverified)
            elif conn and p.id is not None:
                db.remove_match(conn, p.id, lst.id)

    try:
        for lst in module.collect(client, combined_query(profiles), prior.__contains__, max_pages):
            seen += 1
            if lst.id in prior:
                if conn:
                    db.touch(conn, lst)
                continue
            if lst.id in known:  # already handled this run (e.g. a featured ad repeated across pages)
                continue
            if wants_detail(lst):
                enrich(lst)
            store_and_match(lst)
            known.add(lst.id)
            new += 1
        # Catch up on recent listings an earlier run stored without details.
        if conn:
            for lst in db.pending_details(conn, name):
                if wants_detail(lst):
                    enrich(lst)
                    if lst.detail_fetched:
                        store_and_match(lst)
    except Blocked as e:
        error = f"blocked: {e}"
        log.error("%s: %s", name, error)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        log.exception("%s failed", name)
    finally:
        if conn:
            db.finish_run(conn, run_id, seen, new, client.requests_made, error)
    log.info("%s: seen=%d new=%d details=%d matches=%d requests=%d%s", name, seen, new, details,
             len(matches), client.requests_made, f" error={error}" if error else "")
    return matches


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", nargs="+", default=list(SOURCES), choices=list(SOURCES))
    ap.add_argument("--max-pages", type=int, default=5)
    ap.add_argument("--max-details", type=int, default=40)
    ap.add_argument("--dry-run", action="store_true", help="no database; print matches")
    ap.add_argument("--criteria", type=Path, help="JSON criteria file (dry runs)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    conn = None
    if args.dry_run:
        crit = json.loads(args.criteria.read_text()) if args.criteria else {}
        profiles = [Profile(None, "local", Criteria.from_dict(crit))]
    else:
        conn = db.connect()
        db.apply_schema(conn)
        profiles = [Profile(r["id"], r["name"], Criteria.from_dict(r["criteria"])) for r in db.active_profiles(conn)]
        if not profiles:
            log.warning("no active profiles; collecting without matching")

    failed = False
    for name in args.sources:
        found = poll_source(name, profiles, conn, args.max_pages, args.max_details)
        if args.dry_run:
            for _, lst, unverified in found:
                flag = f"  [unverified: {', '.join(unverified)}]" if unverified else ""
                print(f"{lst.source:9} £{lst.price_pcm:>5} {lst.kind:5} {lst.outcode or '?':5} {lst.title[:60]}{flag}\n"
                      f"          {lst.url}")
    if conn:
        failed = any(r["error"] for r in conn.execute(
            "select error from runs where started_at > now() - interval '30 minutes'"))
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
