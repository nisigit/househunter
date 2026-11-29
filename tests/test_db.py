"""Integration tests against a real Postgres. Skipped unless TEST_DATABASE_URL is set, e.g.

    docker run -d --name househunter-pg -e POSTGRES_PASSWORD=dev -e POSTGRES_DB=househunter -p 54329:5432 postgres:16-alpine
    docker exec househunter-pg psql -U postgres -c "create database househunter_test"
    TEST_DATABASE_URL=postgresql://postgres:dev@localhost:54329/househunter_test uv run pytest
"""

import os

import pytest

from househunter import db
from househunter.models import Listing, RoomOption

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")


@pytest.fixture
def conn():
    c = db.connect(URL)
    c.execute("drop table if exists alert_checkpoints, poll_trigger, listing_splits, commutes, matches, profiles, runs, listings cascade")
    db.apply_schema(c)
    db.apply_schema(c)  # idempotent
    yield c
    c.close()


def card(**kw) -> Listing:
    d = dict(source="spareroom", source_id="42", url="u", kind="room", title="Room", price_amount=900,
             price_period="pcm", outcode="E8")
    d.update(kw)
    return Listing(**d)


def test_insert_then_refresh_keeps_detail_fields(conn):
    detailed = card(lat=51.5, lng=-0.07, housemates=2, total_rooms=3, detail_fetched=True,
                    room_options=[RoomOption(900, "pcm", "double", True)], ensuite=True)
    assert db.upsert(conn, detailed, {"name": "Dalston Junction", "modes": ["overground"]}, 310.4) is True

    # Later poll sees only the search card: must not wipe what the detail page told us.
    assert db.upsert(conn, card(), None, None) is False
    row = conn.execute("select * from listings where id = 'spareroom:42'").fetchone()
    assert (row["lat"], row["housemates"], row["max_sharers"], row["ensuite"]) == (51.5, 2, 2, True)
    assert row["detail_fetched"] and row["station_name"] == "Dalston Junction" and row["station_m"] == 310
    assert row["room_options"][0]["ensuite"] is True and row["room_options"][0]["price_pcm"] == 900
    assert db.known_ids(conn, "spareroom") == {"spareroom:42"}


def test_price_change_is_recorded(conn):
    db.upsert(conn, card(), None, None)
    db.upsert(conn, card(price_amount=850), None, None)
    db.upsert(conn, card(price_amount=850), None, None)
    row = conn.execute("select price_pcm, price_history from listings").fetchone()
    assert row["price_pcm"] == 850
    assert [h["price_pcm"] for h in row["price_history"]] == [900]


def test_touch_only_updates_price_and_last_seen(conn):
    db.upsert(conn, card(summary="Full description from the detail page", detail_fetched=True), None, None)
    db.touch(conn, card(summary="short card text", price_amount=875))
    row = conn.execute("select summary, price_pcm, price_history from listings").fetchone()
    assert row["summary"] == "Full description from the detail page" and row["price_pcm"] == 875
    assert [h["price_pcm"] for h in row["price_history"]] == [900]


def test_pending_details_round_trip(conn):
    db.upsert(conn, card(room_options=[RoomOption(900, "pcm", "double", False)]), None, None)
    db.upsert(conn, card(source_id="43", detail_fetched=True), None, None)
    [pending] = db.pending_details(conn, "spareroom")
    assert pending.id == "spareroom:42" and pending.price_pcm == 900 and pending.outcode == "E8"
    assert pending.room_options == [RoomOption(900, "pcm", "double", False)]


def test_matches_and_runs(conn):
    db.upsert(conn, card(), None, None)
    pid = conn.execute("insert into profiles (name, criteria) values ('rooms', '{\"kinds\": [\"room\"]}') "
                       "returning id").fetchone()["id"]
    assert [p["name"] for p in db.active_profiles(conn)] == ["rooms"]
    db.record_match(conn, pid, "spareroom:42", ["sharers"])
    db.record_match(conn, pid, "spareroom:42", [])
    m = conn.execute("select unverified, state, notified_at from matches").fetchone()
    assert m == {"unverified": [], "state": "new", "notified_at": None}

    run = db.start_run(conn, "spareroom")
    db.finish_run(conn, run, seen=11, new=3, requests=5, error=None)
    r = conn.execute("select seen, new, requests, finished_at is not null as done from runs").fetchone()
    assert r == {"seen": 11, "new": 3, "requests": 5, "done": True}
