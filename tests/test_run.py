"""Pipeline behaviour with a fake source (no network). Needs TEST_DATABASE_URL like test_db.py."""

import os

import pytest

from househunter import db, run
from househunter.matching import Criteria
from househunter.models import Listing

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
    c.execute("drop table if exists poll_trigger, listing_splits, commutes, matches, profiles, runs, listings cascade")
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
