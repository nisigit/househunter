"""Pipeline behaviour with a fake source (no network). Needs TEST_DATABASE_URL like test_db.py."""

import os

import pytest

from househunter import alerts, db, run
from househunter.matching import Criteria
from househunter.models import Listing
from tests.alert_mail import FakeIMAP, openrent_mail, zoopla_card, zoopla_mail
from tests.test_alerts import SETTINGS, StubGeocoder

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")


class FakeSource:
    """Pages of search cards; detail fetch reveals the room is not en-suite."""

    def __init__(self, pages):
        self.pages = pages
        self.pages_served = 0
        self.enriched: list[str] = []

    def collect(self, client, query, is_known, max_pages):
        for page in self.pages[:max_pages]:
            self.pages_served += 1
            cards = [Listing(source="fake", source_id=i, url="u", kind="room", title="Room", price_amount=800,
                             price_period="pcm", lat=51.546, lng=-0.075) for i in page]
            yield from cards
            if all(is_known(c.id) for c in cards):
                break

    def enrich(self, client, lst):
        self.enriched.append(lst.source_id)
        lst.ensuite, lst.detail_fetched = False, True
        return lst


@pytest.fixture
def conn(monkeypatch):
    c = db.connect(URL)
    c.execute("drop table if exists alert_checkpoints, poll_trigger, listing_splits, commutes, matches, profiles, runs, listings cascade")
    db.apply_schema(c)
    yield c
    c.close()


def profile(conn, criteria: dict) -> run.Profile:
    pid = conn.execute("insert into profiles (name, criteria) values ('p', %s) returning id",
                       (__import__("json").dumps(criteria),)).fetchone()["id"]
    return run.Profile(pid, "p", Criteria.from_dict(criteria))


def matched(conn) -> set[str]:
    return {r["listing_id"] for r in conn.execute("select listing_id from matches")}


def test_detail_budget_catch_up_and_stale_match_removal(conn, monkeypatch):
    src = FakeSource([["1", "2", "3"], ["4", "5"]])
    monkeypatch.setitem(run.SOURCES, "fake", src)
    p = profile(conn, {"kinds": ["room"], "ensuite_only": True})

    # Budget of 1 detail: listing 1 is enriched (not en-suite -> no match); 2-5 match as "en-suite unverified".
    run.poll_source("fake", [p], conn, max_pages=5, max_details=1)
    assert src.enriched == ["1"]
    assert matched(conn) == {"fake:2", "fake:3", "fake:4", "fake:5"}

    # Next poll: page 1 is all known, so paging stops; catch-up enriches the rest and drops the stale matches.
    src.pages_served = 0
    run.poll_source("fake", [p], conn, max_pages=5, max_details=10)
    assert src.pages_served == 1
    assert sorted(src.enriched) == ["1", "2", "3", "4", "5"]
    assert matched(conn) == set()
    assert db.pending_details(conn, "fake") == []


def test_user_actions_survive_rematch(conn, monkeypatch):
    src = FakeSource([["1"]])
    monkeypatch.setitem(run.SOURCES, "fake", src)
    p = profile(conn, {"kinds": ["room"], "ensuite_only": True})
    run.poll_source("fake", [p], conn, max_details=0)
    conn.execute("update matches set state = 'shortlisted'")
    run.poll_source("fake", [p], conn, max_details=10)
    assert matched(conn) == {"fake:1"}  # shortlisted by the user: kept even though it no longer matches


# ── Alert emails through the whole pipeline ─────────────────────────────────

def alert_source(conn, imap, geocoder=None, name="zoopla"):
    return alerts.AlertSource(name, SETTINGS, alerts.DbCheckpoints(conn), geocoder or StubGeocoder(), connect=imap)


def test_alert_emails_store_locate_match_and_checkpoint(conn):
    imap = FakeIMAP({
        11: zoopla_mail([zoopla_card("99000101", "&pound;1,500 pcm", "1 bed flat to rent", "Lantern Row, E8"),
                         zoopla_card("99000102", "&pound;2,600 pcm", "2 bed flat to rent", "Quill Street, E9")]),
        12: openrent_mail([("9900101", "1 Bed Flat, Testbed Road, N1 7ZZ - £1,450")]),
    })
    geocoder = StubGeocoder()  # districts -> (51.546, -0.075); full postcodes -> (51.5301, -0.1001)
    p = profile(conn, {"kinds": ["whole"], "max_price_pcm": 2000, "max_station_m": 1000,
                       "areas": [{"center": [-0.075, 51.55], "radius_m": 1500}]})

    def poll(name):
        return run.poll_source(name, [p], conn, module=alert_source(conn, imap, geocoder, name))

    poll("zoopla")
    poll("openrent")
    rows = {r["id"]: r for r in conn.execute("select * from listings")}
    assert set(rows) == {"zoopla:99000101", "zoopla:99000102", "openrent:9900101"}
    z, o = rows["zoopla:99000101"], rows["openrent:9900101"]
    assert (z["lat"], z["location_approx"], z["detail_fetched"]) == (51.546, True, True)
    assert z["station_name"] is not None and z["image_url"].startswith("https://lid.zoocdn.com/")
    assert (o["lat"], o["location_approx"]) == (51.5301, False)  # full postcode: precise
    assert rows["zoopla:99000102"]["lat"] is None  # over every profile's budget: never looked up
    m = {r["listing_id"]: r["unverified"] for r in conn.execute("select listing_id, unverified from matches")}
    assert set(m) == {"zoopla:99000101"}  # the OpenRent flat is precisely outside the area
    assert set(m["zoopla:99000101"]) == {"area", "station"}  # approximate: flagged, not confirmed
    assert db.alert_checkpoint(conn, "zoopla", SETTINGS.key) == (7, 11)
    assert db.alert_checkpoint(conn, "openrent", SETTINGS.key) == (7, 12)
    assert [r["new"] for r in conn.execute("select new from runs order by id")] == [2, 1]

    # A price-reduced alert for a stored listing updates its price; nothing is read twice.
    imap.messages[13] = zoopla_mail([zoopla_card("99000101", "&pound;1,400 pcm", "1 bed flat to rent",
                                                 "Lantern Row, E8", reduced="Reduced by &pound;100 pcm")])
    poll("zoopla")
    row = conn.execute("select price_pcm, price_history from listings where id = 'zoopla:99000101'").fetchone()
    assert row["price_pcm"] == 1400 and [h["price_pcm"] for h in row["price_history"]] == [1500]
    assert [r["seen"] for r in conn.execute("select seen from runs where source = 'zoopla' order by id")] == [2, 1]
    assert db.alert_checkpoint(conn, "zoopla", SETTINGS.key) == (7, 13)


def test_alert_listing_located_on_a_later_poll_after_an_outage(conn):
    imap = FakeIMAP({1: zoopla_mail([zoopla_card("99000201", "&pound;1,500 pcm", "1 bed flat to rent",
                                                 "Lantern Row, E8")])})
    p = profile(conn, {"kinds": ["whole"], "max_station_m": 1000})
    for fail in (True, False):
        run.poll_source("zoopla", [p], conn, module=alert_source(conn, imap, StubGeocoder(fail=fail)))
        row = conn.execute("select lat, detail_fetched from listings").fetchone()
        assert (row["lat"] is None, row["detail_fetched"]) == (fail, not fail)
    assert matched(conn) == {"zoopla:99000201"}


def test_mailbox_failure_leaves_other_sources_running(conn, monkeypatch, caplog):
    assert run.poll_source("zoopla", [], conn, module=alert_source(conn, FakeIMAP(password="wrong"))) == []
    assert conn.execute("select error from runs").fetchone()["error"] == "AlertsError: mailbox: OSError"
    assert "inbox@example.invalid" not in caplog.text and "Invalid credentials" not in caplog.text
    monkeypatch.setitem(run.SOURCES, "fake", FakeSource([["1"]]))
    run.poll_source("fake", [], conn)
    assert conn.execute("select count(*) from listings").fetchone()["count"] == 1


def test_alert_store_failure_keeps_the_message_private_and_rereads(conn, monkeypatch, caplog):
    imap = FakeIMAP({1: zoopla_mail([zoopla_card("99000351", "&pound;1,500 pcm", "1 bed flat to rent",
                                                 "Lantern Row, E8")])})
    p = profile(conn, {"kinds": ["whole"]})
    upsert = db.upsert

    def failing(conn, lst, *a):
        raise RuntimeError(f"Failing row contains ({lst.address})")
    monkeypatch.setattr(db, "upsert", failing)
    run.poll_source("zoopla", [p], conn, module=alert_source(conn, imap))
    assert conn.execute("select error from runs").fetchone()["error"] == "RuntimeError"
    assert "Lantern" not in caplog.text and "RuntimeError" in caplog.text
    assert db.alert_checkpoint(conn, "zoopla", SETTINGS.key) is None

    monkeypatch.setattr(db, "upsert", upsert)  # fixed: the next poll reads the same mail again
    run.poll_source("zoopla", [p], conn, module=alert_source(conn, imap))
    assert matched(conn) == {"zoopla:99000351"}
    assert db.alert_checkpoint(conn, "zoopla", SETTINGS.key) == (7, 1)


def test_unreadable_alert_fails_the_run_but_still_catches_up(conn):
    from tests.alert_mail import mail
    imap = FakeIMAP({1: zoopla_mail([zoopla_card("99000301", "&pound;1,500 pcm", "1 bed flat to rent",
                                                 "Lantern Row, E8")])})
    p = profile(conn, {"kinds": ["whole"]})
    run.poll_source("zoopla", [p], conn, module=alert_source(conn, imap, StubGeocoder(fail=True)))
    imap.messages[2] = mail("propertyalerts@comms.zoopla.co.uk", "<p>New layout £1,500 pcm</p>", None)
    run.poll_source("zoopla", [p], conn, module=alert_source(conn, imap))
    errors = [r["error"] for r in conn.execute("select error from runs order by id")]
    assert errors == [None, "alert mail not read: 0 failed sender checks, 1 had no listing we could parse"]
    assert conn.execute("select lat from listings").fetchone()["lat"] == 51.546  # located by the catch-up


def test_main_skips_alerts_without_a_mailbox(conn, monkeypatch, caplog):
    for key in ("ALERTS_IMAP_ADDRESS", "ALERTS_IMAP_PASSWORD", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setitem(run.SOURCES, "fake", FakeSource([["1"]]))
    monkeypatch.setattr("sys.argv", ["run", "--sources", "fake", "zoopla", "openrent"])
    caplog.set_level("INFO")
    with pytest.raises(SystemExit) as e:
        run.main()
    assert e.value.code == 0
    assert "no mailbox configured" in caplog.text
    assert [r["source"] for r in conn.execute("select source from runs")] == ["fake"]
