import os
import smtplib
from datetime import date

import pytest

from househunter import db, digest
from househunter.digest import Item, render_html, render_text, subject, what
from househunter.matching import Criteria
from househunter.models import Listing, RoomOption

TODAY = date(2026, 11, 28)


def flat(**kw) -> Listing:
    d = dict(source="rightmove", source_id="1", url="https://www.rightmove.co.uk/properties/1", kind="whole",
             title="1 bed flat to rent", price_amount=1850, price_period="pcm", bedrooms=1,
             property_type="Flat", address="Kingsland Road, London E8", outcode="E8")
    d.update(kw)
    return Listing(**d)


def test_what_describes_the_fitting_room():
    c = Criteria(kinds=["room"], max_price_pcm=1000, ensuite_only=True)
    lst = flat(kind="room", bedrooms=None, room_options=[
        RoomOption(1100, "pcm", "double", True), RoomOption(950, "pcm", "double", True),
        RoomOption(700, "pcm", "single", False)])
    assert what(lst, c) == "Double room, en-suite (£950)"
    assert what(flat(bedrooms=0, property_type="Studio"), Criteria()) == "Studio"
    assert what(flat(bedrooms=0), Criteria()) == "Studio flat"
    assert what(flat(), Criteria()) == "1 bed flat"


def test_render_escapes_and_flags_unverified():
    lst = flat(title='<script>alert(1)</script> & "quotes"', price_amount=450, price_period="pw",
               available_from=date(2027, 1, 10))
    items = [Item(lst, ["station"], None, None), Item(flat(source_id="2", price_amount=1700), [], "Dalston Junction", 400)]
    html = render_html("Flats", items, Criteria(), more=3, today=TODAY)
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "station distance unknown" in html and "3 more in the next email" in html
    text = render_text("Flats", items, Criteria(), more=0, today=TODAY)
    assert "£1,950 pcm (£450 pw)" in text and "available 10 Jan" in text
    assert "Dalston Junction · 400m, ~6 min walk" in text
    assert subject("Flats", items) == "Flats: 2 new matches, from £1,700 pcm"


def test_approximate_location_shows_estimates_with_one_note():
    from househunter.commute import Destination
    work = Destination("Work", 51.5133, -0.089, 40)
    lst = flat(source="zoopla", address="Example Street, E8", location_approx=True)
    items = [Item(lst, ["area", "station", "commute", "bedrooms"], "Dalston Junction", 700,
                  {work.key: {"minutes": 30, "summary": "Windrush line"}})]
    c = Criteria(commutes=[work])
    for out in (render_text("Flats", items, c, more=0, today=TODAY), render_html("Flats", items, c, more=0, today=TODAY)):
        assert "approximate location: walk and commute times are estimates" in out
        assert "Dalston Junction · ~11 min walk" in out and "700m" not in out  # no false precision
        assert "Work: ~30 min by Windrush line" in out
        assert "bedrooms unknown" in out  # unrelated warnings stay
        for gone in ("exact location unknown", "station distance unknown", "commute time not confirmed"):
            assert gone not in out
        assert "Zoopla" in out


def test_precise_location_keeps_its_own_warnings():
    items = [Item(flat(), ["station", "commute"], None, None)]
    text = render_text("Flats", items, Criteria(), more=0, today=TODAY)
    assert "station distance unknown" in text and "commute time not confirmed" in text
    assert "approximate location" not in text


URL = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture
def conn():
    if not URL:
        pytest.skip("TEST_DATABASE_URL not set")
    c = db.connect(URL)
    c.execute("drop table if exists alert_checkpoints, poll_trigger, listing_splits, commutes, matches, profiles, runs, listings cascade")
    db.apply_schema(c)
    yield c
    c.close()


def seed(conn, n: int, email: str | None = "me@example.com") -> int:
    pid = conn.execute("insert into profiles (name, email, criteria) values ('Flats', %s, %s) returning id",
                       (email, '{"kinds": ["whole"]}')).fetchone()["id"]
    for i in range(n):
        lst = flat(source_id=str(i), price_amount=1500 + i)
        db.upsert(conn, lst, {"name": "Dalston Junction", "modes": ["overground"]}, 300)
        db.record_match(conn, pid, lst.id, [])
    return pid


def test_send_marks_batch_and_leaves_the_rest(conn, monkeypatch):
    monkeypatch.setattr(digest, "MAX_PER_EMAIL", 3)
    pid = seed(conn, 5)
    conn.execute("update matches set state = 'hidden' where listing_id = 'rightmove:4'")
    sent = []
    assert digest.send_digests(conn, "bot@example.com", sent.append, TODAY)
    assert len(sent) == 1 and sent[0]["To"] == "me@example.com"
    assert "1 more in the next email" in sent[0].get_body(("plain",)).get_content()
    assert digest.send_digests(conn, "bot@example.com", sent.append, TODAY)
    assert len(sent) == 2 and sent[1]["Subject"].startswith("Flats: 1 new match,")
    assert digest.send_digests(conn, "bot@example.com", sent.append, TODAY) and len(sent) == 2  # nothing left
    unsent = conn.execute("select listing_id from matches where profile_id = %s and notified_at is null",
                          (pid,)).fetchall()
    assert unsent == [{"listing_id": "rightmove:4"}]  # hidden: never sent


def test_failed_send_keeps_matches_for_next_time(conn):
    seed(conn, 2)

    def boom(msg):
        raise smtplib.SMTPRecipientsRefused({"me@example.com": (550, b"no")})

    assert not digest.send_digests(conn, "bot@example.com", boom, TODAY)
    sent = []
    assert digest.send_digests(conn, "bot@example.com", sent.append, TODAY) and len(sent) == 1


def test_preview_marks_nothing(conn):
    seed(conn, 2)
    digest.send_digests(conn, "x@example.invalid", lambda m: None, TODAY, mark=False)
    assert conn.execute("select count(*) from matches where notified_at is null").fetchone()["count"] == 2


def test_commute_lines_follow_profile_places():
    from househunter.commute import Destination
    work, gym = Destination("Work", 51.5133, -0.089, 40), Destination("Gym", 51.5, -0.1)
    c = Criteria(commutes=[work, gym])
    it = Item(flat(), [], None, None, {work.key: {"minutes": 32, "summary": "Windrush line, District line"},
                                       gym.key: {"minutes": None, "summary": None}})
    text = render_text("Flats", [it], c, more=0, today=TODAY)
    assert "Work: 32 min by Windrush line, District line" in text
    assert "Gym: no public transport route found" in text


def test_token_expiry_warning_in_the_footer(conn):
    from datetime import UTC, datetime
    seed(conn, 1)
    sent = []
    db.set_poll_token_expiry(conn, datetime(2026, 12, 20, tzinfo=UTC))  # 22 days away: no warning yet
    assert digest.token_notice(conn, TODAY) is None
    db.set_poll_token_expiry(conn, datetime(2026, 12, 12, tzinfo=UTC))
    assert digest.send_digests(conn, "bot@example.com", sent.append, TODAY)
    text, html = (sent[0].get_body((kind,)).get_content() for kind in ("plain", "html"))
    assert "starts each poll expires on 12 December" in text and "starts each poll expires on 12 December" in html
    assert "python -m househunter.trigger install" in text
    db.set_poll_token_expiry(conn, datetime(2026, 11, 27, tzinfo=UTC))
    assert "expired on 27 November" in digest.token_notice(conn, TODAY)
