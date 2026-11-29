import json
import os
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from househunter.models import Listing, RoomOption

SCHEMA = Path(__file__).resolve().parent.parent / "db" / "schema.sql"

# Nullable fields a later, thinner sighting (e.g. a search card) must not wipe out.
_KEEP_IF_NULL = [
    "lat", "lng", "address", "outcode", "bedrooms", "bathrooms", "property_type", "ensuite",
    "housemates", "total_rooms", "max_sharers", "bills_included", "furnished", "available_from",
    "listed_at", "image_url", "summary", "agent", "station_name", "station_modes", "station_m",
]


def connect(url: str | None = None) -> psycopg.Connection:
    return psycopg.connect(url or os.environ["DATABASE_URL"], row_factory=dict_row, autocommit=True)


def apply_schema(conn: psycopg.Connection) -> None:
    conn.execute(SCHEMA.read_text())


def known_ids(conn: psycopg.Connection, source: str) -> set[str]:
    return {r["id"] for r in conn.execute("select id from listings where source = %s", (source,))}


def upsert(conn: psycopg.Connection, lst: Listing, station: dict | None, station_m: float | None) -> bool:
    """Insert or refresh a listing. Returns True if it was new."""
    row = {
        "id": lst.id, "source": lst.source, "source_id": lst.source_id, "url": lst.url, "kind": lst.kind,
        "title": lst.title, "price_amount": lst.price_amount, "price_period": lst.price_period,
        "price_pcm": lst.price_pcm, "lat": lst.lat, "lng": lst.lng, "location_approx": lst.location_approx,
        "address": lst.address,
        "outcode": lst.outcode, "bedrooms": lst.bedrooms, "bathrooms": lst.bathrooms,
        "property_type": lst.property_type,
        "room_options": Jsonb([asdict(r) | {"price_pcm": r.price_pcm} for r in lst.room_options]),
        "ensuite": lst.ensuite, "housemates": lst.housemates, "total_rooms": lst.total_rooms,
        "max_sharers": lst.max_sharers, "bills_included": lst.bills_included, "furnished": lst.furnished,
        "available_from": lst.available_from, "listed_at": lst.listed_at, "image_url": lst.image_url,
        "summary": lst.summary, "agent": lst.agent,
        "station_name": station["name"] if station else None,
        "station_modes": station["modes"] if station else None,
        "station_m": round(station_m) if station_m is not None else None,
        "detail_fetched": lst.detail_fetched, "raw": Jsonb(json.loads(json.dumps(lst.raw, default=str))),
    }
    cols = list(row)
    updates = [
        f"{c} = coalesce(excluded.{c}, listings.{c})" if c in _KEEP_IF_NULL else f"{c} = excluded.{c}"
        for c in cols if c not in ("id", "source", "source_id", "room_options", "detail_fetched", "location_approx")
    ]
    sql = f"""
        insert into listings ({", ".join(cols)}) values ({", ".join(f"%({c})s" for c in cols)})
        on conflict (id) do update set
            {", ".join(updates)},
            room_options = case when jsonb_array_length(excluded.room_options) > 0
                                then excluded.room_options else listings.room_options end,
            detail_fetched = listings.detail_fetched or excluded.detail_fetched,
            -- Describes lat/lng, so it changes only when they do.
            location_approx = case when excluded.lat is null then listings.location_approx
                                   else excluded.location_approx end,
            last_seen_at = now(),
            price_history = case when listings.price_pcm <> excluded.price_pcm
                then listings.price_history || jsonb_build_array(
                    jsonb_build_object('at', now(), 'price_pcm', listings.price_pcm))
                else listings.price_history end
        returning (xmax = 0) as inserted
    """
    return conn.execute(sql, row).fetchone()["inserted"]


def touch(conn: psycopg.Connection, lst: Listing) -> None:
    """Re-sighting of a stored listing: bump last_seen and track price changes, leave everything else."""
    conn.execute(
        """update listings set last_seen_at = now(),
               price_history = case when price_pcm <> %(pcm)s then price_history || jsonb_build_array(
                   jsonb_build_object('at', now(), 'price_pcm', price_pcm)) else price_history end,
               price_amount = %(amount)s, price_period = %(period)s, price_pcm = %(pcm)s
           where id = %(id)s""",
        {"id": lst.id, "pcm": lst.price_pcm, "amount": lst.price_amount, "period": lst.price_period},
    )


_LISTING_FIELDS = [
    "source", "source_id", "url", "kind", "title", "lat", "lng", "location_approx", "address", "outcode", "bedrooms",
    "bathrooms", "property_type", "ensuite", "housemates", "total_rooms", "bills_included", "furnished",
    "available_from", "listed_at", "image_url", "summary", "agent", "raw", "detail_fetched",
]


def pending_details(conn: psycopg.Connection, source: str, days: int = 7) -> list[Listing]:
    """Recent listings still missing their detail fetch (e.g. a run hit its detail budget)."""
    rows = conn.execute(
        """select * from listings where source = %s and not detail_fetched
           and first_seen_at > now() - make_interval(days => %s) order by first_seen_at desc""",
        (source, days),
    )
    return [listing_from_row(r) for r in rows]


def listing_from_row(r: dict) -> Listing:
    return Listing(
        **{f: r[f] for f in _LISTING_FIELDS},
        price_amount=float(r["price_amount"]),
        price_period=r["price_period"],
        room_options=[RoomOption(o["price_amount"], o["price_period"], o.get("room_type"), o.get("ensuite"))
                      for o in r["room_options"]],
    )


def commute_minutes(conn: psycopg.Connection, listing_id: str) -> dict[str, int | None]:
    return {r["dest_key"]: r["minutes"] for r in conn.execute(
        "select dest_key, minutes from commutes where listing_id = %s", (listing_id,))}


def commutes_for(conn: psycopg.Connection, listing_ids: list[str]) -> dict[str, dict[str, dict]]:
    """listing id -> dest key -> {"minutes", "summary"}."""
    out: dict[str, dict[str, dict]] = {}
    for r in conn.execute("select listing_id, dest_key, minutes, summary from commutes where listing_id = any(%s)",
                          (listing_ids,)):
        out.setdefault(r["listing_id"], {})[r["dest_key"]] = {"minutes": r["minutes"], "summary": r["summary"]}
    return out


def save_commute(conn: psycopg.Connection, listing_id: str, dest_key: str, minutes: int | None,
                 summary: str | None) -> None:
    conn.execute(
        """insert into commutes (listing_id, dest_key, minutes, summary) values (%s, %s, %s, %s)
           on conflict (listing_id, dest_key) do update set minutes = excluded.minutes,
               summary = excluded.summary, computed_at = now()""",
        (listing_id, dest_key, minutes, summary),
    )


def matches_missing_commutes(conn: psycopg.Connection, profile_id: int, dest_keys: list[str]) -> list[dict]:
    """Listing rows (newest match first) matched to the profile, located, not hidden, lacking any of dest_keys."""
    return list(conn.execute(
        """select l.* from matches m join listings l on l.id = m.listing_id
           where m.profile_id = %(p)s and m.state <> 'hidden' and l.lat is not null and l.lng is not null
             and exists (select 1 from unnest(%(keys)s::text[]) k(key)
                         where not exists (select 1 from commutes c where c.listing_id = l.id and c.dest_key = k.key))
           order by m.matched_at desc""",
        {"p": profile_id, "keys": dest_keys},
    ))


def profiles_needing_rematch(conn: psycopg.Connection) -> set[int]:
    return {r["id"] for r in conn.execute(
        "select id from profiles where active and (rematched_at is null or rematched_at < updated_at)")}


def mark_rematched(conn: psycopg.Connection, profile_id: int) -> None:
    conn.execute("update profiles set rematched_at = now() where id = %s", (profile_id,))


def recent_listings(conn: psycopg.Connection, days: int = 30) -> list[dict]:
    return list(conn.execute("select * from listings where last_seen_at > now() - make_interval(days => %s)",
                             (days,)))


def profile_matches(conn: psycopg.Connection, profile_id: int) -> dict[str, list[str]]:
    """listing id -> unverified, for the profile's current matches."""
    return {r["listing_id"]: r["unverified"] for r in conn.execute(
        "select listing_id, unverified from matches where profile_id = %s", (profile_id,))}


def active_profiles(conn: psycopg.Connection) -> list[dict]:
    return list(conn.execute("select id, name, email, criteria from profiles where active order by id"))


# Review states, strongest first, as SQL: when copies of one flat disagree, the group takes the furthest the
# user got with any copy. Shortlisted beats hidden, so merging never hides something the user liked.
STATE_RANK = "case {} when 'enquired' then 3 when 'shortlisted' then 2 when 'hidden' then 1 else 0 end"


def record_match(conn: psycopg.Connection, profile_id: int, listing_id: str, unverified: list[str]) -> None:
    """A new match on a copy of a flat already in a duplicate group starts in the state the user gave the
    group, and counts as sent if the flat was (see househunter/dedupe.py): hiding one copy hides copies
    found later too, and a flat is emailed once."""
    conn.execute(
        f"""insert into matches (profile_id, listing_id, unverified, state, notified_at)
           select %(p)s, %(l)s, %(u)s, coalesce(g.state, 'new'), g.notified_at from (
               select (array_agg(m.state order by {STATE_RANK.format("m.state")} desc))[1] as state,
                      min(m.notified_at) as notified_at
               from matches m join listings o on o.id = m.listing_id
               join listings me on me.group_id = o.group_id and me.id <> o.id
               where me.id = %(l)s and m.profile_id = %(p)s) g
           on conflict (profile_id, listing_id) do update set unverified = excluded.unverified""",
        {"p": profile_id, "l": listing_id, "u": unverified},
    )


def remove_match(conn: psycopg.Connection, profile_id: int, listing_id: str) -> None:
    """Drop a match that no longer holds (e.g. details arrived and ruled it out), unless the user acted on it."""
    conn.execute("delete from matches where profile_id = %s and listing_id = %s and state = 'new'",
                 (profile_id, listing_id))


def start_run(conn: psycopg.Connection, source: str) -> int:
    return conn.execute("insert into runs (source) values (%s) returning id", (source,)).fetchone()["id"]


def finish_run(conn: psycopg.Connection, run_id: int, seen: int, new: int, requests: int,
               error: str | None = None) -> None:
    conn.execute(
        "update runs set finished_at = now(), seen = %s, new = %s, requests = %s, error = %s where id = %s",
        (seen, new, requests, error, run_id),
    )


def alert_checkpoint(conn: psycopg.Connection, source: str, mailbox: str) -> tuple[int, int] | None:
    """(UIDVALIDITY, last processed UID) for a source's alert emails in a mailbox, if any were read before."""
    r = conn.execute("select uidvalidity, last_uid from alert_checkpoints where source = %s and mailbox = %s",
                     (source, mailbox)).fetchone()
    return (r["uidvalidity"], r["last_uid"]) if r else None


def save_alert_checkpoint(conn: psycopg.Connection, source: str, mailbox: str, uidvalidity: int,
                          last_uid: int) -> None:
    conn.execute(
        """insert into alert_checkpoints (source, mailbox, uidvalidity, last_uid) values (%s, %s, %s, %s)
           on conflict (source, mailbox) do update set uidvalidity = excluded.uidvalidity,
               last_uid = excluded.last_uid, updated_at = now()""",
        (source, mailbox, uidvalidity, last_uid),
    )


def poll_token_expiry(conn: psycopg.Connection) -> datetime | None:
    """When the GitHub token that starts each poll expires (see househunter/trigger.py); None if unknown or never."""
    row = conn.execute("select token_expires_at from poll_trigger").fetchone()
    return row["token_expires_at"] if row else None


def set_poll_token_expiry(conn: psycopg.Connection, expires_at: datetime | None) -> None:
    conn.execute(
        """insert into poll_trigger (token_expires_at) values (%s)
           on conflict (id) do update set token_expires_at = excluded.token_expires_at, updated_at = now()""",
        (expires_at,),
    )


def last_poll_started(conn: psycopg.Connection) -> datetime | None:
    return conn.execute("select max(started_at) as t from runs").fetchone()["t"]
