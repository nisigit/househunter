import os
from datetime import date

import httpx
import pytest

from househunter import db
from househunter.commute import Commute, Destination, Planner, next_weekday, parse_journeys
from househunter.matching import Criteria, match
from househunter.models import Listing
from househunter.run import Profile, refresh_commutes

WORK = Destination("Work", 51.5133, -0.0890, max_minutes=40)


def leg(mode, name="", minutes=5):
    return {"mode": {"name": mode}, "routeOptions": [{"name": name}], "duration": minutes}


def journey(minutes, *legs):
    return {"duration": minutes, "legs": list(legs)}


def test_parse_picks_fastest_and_names_lines():
    data = {"journeys": [
        journey(35, leg("walking"), leg("bus", "8"), leg("walking")),
        journey(31, leg("walking"), leg("overground", "Windrush"), leg("tube", "District"),
                leg("tube", "District"), leg("elizabeth-line", "Elizabeth line"), leg("walking")),
    ]}
    assert parse_journeys(data) == Commute(31, "Windrush line, District line, Elizabeth line")
    assert parse_journeys({"journeys": [journey(12, leg("walking"))]}) == Commute(12, "Walk")
    assert parse_journeys({"journeys": []}) is None


def test_next_weekday_skips_weekends():
    assert next_weekday(date(2026, 11, 27)) == date(2026, 11, 30)  # Friday -> Monday
    assert next_weekday(date(2026, 11, 28)) == date(2026, 11, 30)  # Saturday -> Monday
    assert next_weekday(date(2026, 11, 30)) == date(2026, 12, 1)


def test_planner_requests_arrival_time_and_handles_no_route():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if "51.400000" in req.url.path:
            return httpx.Response(404, json={"message": "no journey"})
        return httpx.Response(200, json={"journeys": [journey(25, leg("tube", "Victoria", 20))]})

    p = Planner(app_key="", min_interval=0, http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert p.commute(51.55, -0.07, WORK, date(2026, 11, 30)) == Commute(25, "Victoria line")
    assert p.commute(51.40, -0.07, WORK, date(2026, 11, 30)) is None
    q = seen[0].url.params
    assert (q["date"], q["time"], q["timeIs"]) == ("20261130", "0900", "Arriving")
    assert seen[0].url.path.endswith("/51.550000,-0.070000/to/51.513300,-0.089000")


def flat(**kw) -> Listing:
    d = dict(source="rightmove", source_id="1", url="u", kind="whole", title="Flat", price_amount=1500,
             price_period="pcm", bedrooms=1, lat=51.546, lng=-0.075, outcode="E8")
    d.update(kw)
    return Listing(**d)


def test_match_on_commute_limit():
    c = Criteria(commutes=[WORK, Destination("Gym", 51.5, -0.1)])  # Gym: shown only, no limit
    assert match(flat(), c, commute_minutes={WORK.key: 35}).ok
    assert not match(flat(), c, commute_minutes={WORK.key: 45}).ok
    m = match(flat(), c, commute_minutes={})
    assert m.ok and m.unverified == ["commute"]
    assert match(flat(), Criteria(commutes=[Destination("Gym", 51.5, -0.1)])).unverified == []


URL = os.environ.get("TEST_DATABASE_URL")


class FakePlanner:
    def __init__(self, minutes_by_lat):
        self.minutes_by_lat = minutes_by_lat
        self.calls = 0

    def commute(self, lat, lng, dest, day):
        self.calls += 1
        m = self.minutes_by_lat.get(lat)
        return Commute(m, "Victoria line") if m is not None else None


@pytest.fixture
def conn():
    if not URL:
        pytest.skip("TEST_DATABASE_URL not set")
    c = db.connect(URL)
    c.execute("drop table if exists alert_checkpoints, poll_trigger, listing_splits, commutes, matches, profiles, runs, listings cascade")
    db.apply_schema(c)
    yield c
    c.close()


def test_refresh_commutes_filters_caches_and_respects_budget(conn):
    crit = {"kinds": ["whole"], "commutes": [{"label": "Work", "lat": WORK.lat, "lng": WORK.lng, "max_minutes": 40}]}
    pid = conn.execute("insert into profiles (name, criteria) values ('Flats', %s) returning id",
                       (db.Jsonb(crit),)).fetchone()["id"]
    profile = Profile(pid, "Flats", Criteria.from_dict(crit))
    for i, lat in enumerate([51.50, 51.51, 51.52]):
        lst = flat(source_id=str(i), lat=lat)
        db.upsert(conn, lst, None, None)
        db.record_match(conn, pid, lst.id, ["commute"])
    conn.execute("update matches set state = 'shortlisted' where listing_id = 'rightmove:1'")

    planner = FakePlanner({51.50: 30, 51.51: 55, 51.52: None})
    assert refresh_commutes(conn, [profile], planner, budget=2) == 2
    assert refresh_commutes(conn, [profile], planner, budget=10) == 1  # only the one left
    assert refresh_commutes(conn, [profile], planner, budget=10) == 0  # all cached now

    rows = {r["listing_id"]: r for r in conn.execute("select listing_id, state, unverified from matches")}
    assert rows["rightmove:0"]["unverified"] == []              # 30 min: kept, verified
    assert rows["rightmove:1"]["state"] == "shortlisted"         # 55 min, but the user shortlisted it: kept
    assert rows["rightmove:2"]["unverified"] == ["commute"]      # no route: kept, still flagged
    assert db.commutes_for(conn, ["rightmove:0"]) == {"rightmove:0": {WORK.key: {"minutes": 30, "summary": "Victoria line"}}}


def test_refresh_removes_new_match_over_limit(conn):
    crit = {"kinds": ["whole"], "commutes": [{"label": "Work", "lat": WORK.lat, "lng": WORK.lng, "max_minutes": 40}]}
    pid = conn.execute("insert into profiles (name, criteria) values ('Flats', %s) returning id",
                       (db.Jsonb(crit),)).fetchone()["id"]
    db.upsert(conn, flat(lat=51.6), None, None)
    db.record_match(conn, pid, "rightmove:1", ["commute"])
    refresh_commutes(conn, [Profile(pid, "Flats", Criteria.from_dict(crit))], FakePlanner({51.6: 70}))
    assert conn.execute("select count(*) from matches").fetchone()["count"] == 0


def test_request_urls_stay_out_of_public_logs(caplog):
    import logging
    from househunter.logs import setup_logging
    setup_logging()
    caplog.set_level(logging.INFO)
    logging.getLogger("househunter").info("visible")
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"journeys": []})))
    Planner(app_key="secret-key", min_interval=0, http=http).commute(51.55, -0.07, WORK, date(2026, 11, 30))
    assert "visible" in caplog.text
    assert "51.513300" not in caplog.text and "secret-key" not in caplog.text


def test_rematch_after_profile_change(conn):
    from househunter.run import rematch_changed_profiles
    crit = {"kinds": ["whole"], "max_price_pcm": 1500}
    pid = conn.execute("insert into profiles (name, criteria) values ('Flats', %s) returning id",
                       (db.Jsonb(crit),)).fetchone()["id"]
    for i, price in enumerate([1400, 1600, 1800]):
        db.upsert(conn, flat(source_id=str(i), price_amount=price), None, None)
    db.record_match(conn, pid, "rightmove:0", [])

    loosen = {**crit, "max_price_pcm": 1700}
    conn.execute("update profiles set criteria = %s, updated_at = now() where id = %s", (db.Jsonb(loosen), pid))
    profiles = [Profile(pid, "Flats", Criteria.from_dict(loosen))]
    assert rematch_changed_profiles(conn, profiles) == 1
    assert set(db.profile_matches(conn, pid)) == {"rightmove:0", "rightmove:1"}
    assert rematch_changed_profiles(conn, profiles) == 0  # nothing changed since

    tighten = {**crit, "max_price_pcm": 1450}
    conn.execute("update profiles set criteria = %s, updated_at = now() where id = %s", (db.Jsonb(tighten), pid))
    rematch_changed_profiles(conn, [Profile(pid, "Flats", Criteria.from_dict(tighten))])
    assert set(db.profile_matches(conn, pid)) == {"rightmove:0"}
