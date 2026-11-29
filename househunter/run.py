"""One polling pass: collect new listings from each source, enrich, store, and match against profiles.

    uv run python -m househunter.run                  # needs DATABASE_URL
    uv run python -m househunter.run --dry-run --criteria criteria.local.json
"""

import argparse
import json
import logging
import traceback
from dataclasses import dataclass
from pathlib import Path

from datetime import date

from househunter import alerts, db, dedupe
from househunter.logs import setup_logging
from househunter.commute import Planner, next_weekday
from househunter.geo import nearest_station
from househunter.http import Blocked, Client
from househunter.matching import Criteria, coarse_match, match
from househunter.models import Listing
from househunter.postcodes import Geocoder
from househunter.sources import SourceQuery, rightmove, spareroom

log = logging.getLogger("househunter")

SOURCES = {"rightmove": rightmove, "spareroom": spareroom}
ALERT_SOURCES = list(alerts.PARSERS)  # read from alert emails (househunter/alerts), not scraped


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
                max_details: int = 40, module=None) -> list[tuple[Profile, Listing, list[str]]]:
    """Returns new matches as (profile, listing, unverified criteria). `module`: anything with collect and
    enrich, for sources that aren't plain modules (alert emails); defaults to SOURCES[name]."""
    module = module or SOURCES[name]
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
        commutes = db.commute_minutes(conn, lst.id) if conn else {}
        for p in profiles:
            m = match(lst, p.criteria, station_m, commutes)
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
        if name in ALERT_SOURCES and not isinstance(e, alerts.AlertsError):
            # Listings from the user's mailbox can appear in the message (e.g. a database error quoting the
            # row), and logs are public: keep the type and where it was raised, not the message.
            error = type(e).__name__
            log.error("%s failed: %s\n%s", name, error, "".join(traceback.format_tb(e.__traceback__)))
        else:
            error = f"{type(e).__name__}: {e}"
            log.exception("%s failed", name)
    else:
        if error := getattr(module, "error", None):  # a source that carried on past a problem (alert mail)
            log.error("%s: %s", name, error)
    finally:
        if conn:
            db.finish_run(conn, run_id, seen, new, client.requests_made, error)
    log.info("%s: seen=%d new=%d details=%d matches=%d requests=%d%s", name, seen, new, details,
             len(matches), client.requests_made, f" error={error}" if error else "")
    return matches


def rematch_changed_profiles(conn, profiles: list[Profile], days: int = 30) -> int:
    """After a profile's criteria change, re-check every listing seen in the last `days` against it, so a
    loosened limit brings back listings and a tightened one drops them. Writes only what changed.
    Returns the number of profiles re-checked."""
    changed = db.profiles_needing_rematch(conn)
    todo = [p for p in profiles if p.id in changed]
    if not todo:
        return 0
    rows = db.recent_listings(conn, days)
    commutes = db.commutes_for(conn, [r["id"] for r in rows])
    for p in todo:
        current = db.profile_matches(conn, p.id)
        added = removed = 0
        for row in rows:
            lst = db.listing_from_row(row)
            minutes = {k: v["minutes"] for k, v in commutes.get(lst.id, {}).items()}
            m = match(lst, p.criteria, row["station_m"], minutes)
            if m.ok and current.get(lst.id) != m.unverified:
                added += lst.id not in current
                db.record_match(conn, p.id, lst.id, m.unverified)
            elif not m.ok and lst.id in current:
                removed += 1
                db.remove_match(conn, p.id, lst.id)
        db.mark_rematched(conn, p.id)
        log.info("profile %s: criteria changed; re-checked %d listings, +%d -%d matches", p.id, len(rows),
                 added, removed)
    return len(todo)


def refresh_commutes(conn, profiles: list[Profile], planner: Planner, budget: int = 120,
                     today: date | None = None) -> int:
    """Look up missing commute times for each profile's live matches, newest first, then re-check those
    matches: a known time over the limit removes the match (unless the user already acted on it).
    Returns the number of TfL lookups made."""
    day = next_weekday(today or date.today())
    used = 0
    for p in profiles:
        dests = p.criteria.commutes
        if not dests or p.id is None:
            continue
        for row in db.matches_missing_commutes(conn, p.id, [d.key for d in dests]):
            lst = db.listing_from_row(row)
            if row.get("group_id") is not None:  # a copy of the flat on another site may have the times
                dedupe.reuse_commutes(conn, lst.id)
            cached = db.commute_minutes(conn, lst.id)
            for d in dests:
                if d.key in cached:
                    continue
                if used >= budget:
                    log.info("commutes: budget of %d lookups used; the rest wait for the next run", budget)
                    return used
                try:
                    c = planner.commute(lst.lat, lst.lng, d, day)
                except Exception as e:  # one bad lookup shouldn't stop the rest
                    log.warning("%s: commute lookup failed: %s", lst.id, type(e).__name__)
                    used += 1
                    continue
                used += 1
                db.save_commute(conn, lst.id, d.key, c.minutes if c else None, c.summary if c else None)
                cached[d.key] = c.minutes if c else None
            m = match(lst, p.criteria, row["station_m"], cached)
            if m.ok:
                db.record_match(conn, p.id, lst.id, m.unverified)
            else:
                db.remove_match(conn, p.id, lst.id)
    return used


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", nargs="+", default=[*SOURCES, *ALERT_SOURCES], choices=[*SOURCES, *ALERT_SOURCES])
    ap.add_argument("--max-pages", type=int, default=5)
    ap.add_argument("--max-details", type=int, default=40)
    ap.add_argument("--max-commutes", type=int, default=120, help="TfL journey lookups per run")
    ap.add_argument("--reread-alerts", action="store_true",
                    help="read the lookback window of alert mail again, e.g. mail skipped before a parser fix "
                         "(listings already stored only get their price refreshed)")
    ap.add_argument("--dry-run", action="store_true", help="no database; print matches")
    ap.add_argument("--criteria", type=Path, help="JSON criteria file (dry runs)")
    args = ap.parse_args()
    setup_logging()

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
    alert_mailbox = alerts.Settings.from_env()
    if alert_mailbox is None and set(args.sources) & set(ALERT_SOURCES):
        log.info("alerts: no mailbox configured (ALERTS_IMAP_* or GMAIL_*); skipping %s",
                 ", ".join(n for n in args.sources if n in ALERT_SOURCES))
    checkpoints = alerts.DbCheckpoints(conn) if conn else alerts.MemoryCheckpoints()
    geocoder = Geocoder()  # shared, so each postcode is looked up once per poll
    for name in args.sources:
        module = None
        if name in ALERT_SOURCES:
            if alert_mailbox is None:
                continue
            module = alerts.AlertSource(name, alert_mailbox, checkpoints, geocoder, reread=args.reread_alerts)
        found = poll_source(name, profiles, conn, args.max_pages, args.max_details, module)
        if args.dry_run:
            for _, lst, unverified in found:
                flag = f"  [unverified: {', '.join(unverified)}]" if unverified else ""
                print(f"{lst.source:9} £{lst.price_pcm:>5} {lst.kind:5} {lst.outcode or '?':5} {lst.title[:60]}{flag}\n"
                      f"          {lst.url}")
    if geocoder.requests_made:
        log.info("postcodes: lookups=%d failures=%d", geocoder.requests_made, geocoder.failures)
    if conn:
        try:  # group this run's listings with copies on other sites, before anything reads matches
            dedupe.link_pending(conn)
        except Exception as e:
            log.error("duplicate check failed: %s", type(e).__name__)
            failed = True
        try:
            rematch_changed_profiles(conn, profiles)
        except Exception as e:
            log.error("re-check after profile change failed: %s", type(e).__name__)
            failed = True
    if conn and any(p.criteria.commutes for p in profiles):
        planner = Planner()
        try:
            refresh_commutes(conn, profiles, planner, args.max_commutes)
        except Exception as e:  # type only: request URLs carry destination coordinates, and logs are public
            log.error("commutes failed: %s", type(e).__name__)
            failed = True
        log.info("commutes: lookups=%d", planner.requests_made)
    if conn:
        failed = failed or any(r["error"] for r in conn.execute(
            "select error from runs where started_at > now() - interval '30 minutes'"))
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
