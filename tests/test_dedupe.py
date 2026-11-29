"""Cross-source duplicate detection. All listings here are made up."""

import json
import os
from datetime import date, datetime, timedelta, timezone

import pytest

from househunter import db, dedupe, digest
from househunter.commute import Commute, Destination
from househunter.dedupe import Facts, mismatch, streets
from househunter.models import Listing
from househunter.run import Profile, refresh_commutes
from househunter.matching import Criteria

T0 = datetime(2026, 11, 1, 9, tzinfo=timezone.utc)


def flat(source="rightmove", sid="1", **kw) -> Listing:
    d = dict(source=source, source_id=sid, url=f"https://example.com/{source}/{sid}", kind="whole",
             title="1 bed flat", price_amount=1500, price_period="pcm", bedrooms=1, lat=51.546123,
             lng=-0.075456, address="Example Road, London E8", outcode="E8")
    d.update(kw)
    return Listing(**d)


def spareroom(sid="9", **kw) -> Listing:
    """The same flat as `flat()`, as SpareRoom shows it: weekly rent, neighbourhood only, its own pin ~9m off."""
    d = dict(price_amount=346, price_period="pw", lat=51.5462, lng=-0.0755, address="Dalston", title="Lovely flat")
    return flat("spareroom", sid, **(d | kw))


def facts(lst: Listing, first_seen: datetime = T0) -> Facts:
    return Facts.of(lst, first_seen)


# ── Pair rules ────────────────────────────────────────────────────────────

def test_same_flat_on_two_sites():
    rm = facts(flat())
    assert mismatch(rm, facts(spareroom())) is None  # £346 pw = £1,499 pcm, pins 9m apart
    assert mismatch(rm, facts(spareroom(bedrooms=None))) is None  # one side doesn't say
    assert mismatch(rm, facts(spareroom(), T0 + timedelta(days=20))) is None  # listed a few weeks later
    # No pins, but the same full postcode, or the agent's own reference, pins the location instead.
    no_pins = dict(lat=None, lng=None)
    assert mismatch(facts(flat(address="Example Road, London E8 2ZZ", **no_pins)),
                    facts(flat("zoopla", address="Example Road, E8 2ZZ", **no_pins))) is None
    assert mismatch(facts(flat(raw={"agent_ref": "ABC-123"}, **no_pins)),
                    facts(flat("zoopla", raw={"agent_ref": "abc 123"}, **no_pins))) is None
    # Abbreviations and the house number agree.
    assert mismatch(facts(flat(address="12 Example Rd, London E8")),
                    facts(flat("zoopla", address="Flat 2, 12 Example Road, London E8"))) is None


@pytest.mark.parametrize("other, first_seen, reason", [
    (flat("rightmove", "2"), T0, "same source"),
    (spareroom(kind="room"), T0, "kind"),
    (spareroom(bedrooms=2), T0, "bedrooms"),
    (spareroom(bedrooms=0), T0, "bedrooms"),  # studio vs 1 bed
    (spareroom(price_amount=1530, price_period="pcm"), T0, "price"),  # 2% apart
    (spareroom(), T0 + timedelta(days=30), "listed weeks apart"),  # e.g. re-let a month later
    (spareroom(outcode="E9"), T0, "outcode"),
    (flat("zoopla", address="Example Road, London E8 1AA"), T0, "postcode"),  # vs E8 2ZZ below
    (flat("zoopla", address="Sample Street, London E8"), T0, "street"),
    (flat("zoopla", address="48 Example Road, London E8"), T0, "house number"),
    (flat("zoopla", address="Flat 5, Example Road, London E8"), T0, "flat number"),
    (flat("zoopla", raw={"agent_ref": "XYZ-9"}), T0, "agent reference"),
    # Next-door building: precise pins 60m apart prove nothing, and 200m apart rule it out even with one postcode.
    (spareroom(lat=51.546663, lng=-0.075456), T0, "location not confirmed"),
    (flat("zoopla", lat=51.547923, address="Example Road, London E8 2ZZ"), T0, "pins apart"),
    # Pins rounded to 3 decimals (a site hiding the address) can't confirm the location...
    (spareroom(lat=51.546, lng=-0.075), T0, "location not confirmed"),
    # ...and no pin, postcode or reference at all leaves only "same price, same area".
    (spareroom(lat=None, lng=None), T0, "location not confirmed"),
    (spareroom(lat=51.56, lng=-0.075), T0, "pins apart"),  # 1.5km
    # Twin flats in one block, one on each site: whatever the two ads both state has to agree.
    (spareroom(bathrooms=2), T0, "bathrooms"),
    (spareroom(furnished="Unfurnished"), T0, "furnishing"),
    (spareroom(available_from=date(2027, 1, 20)), T0, "available dates"),
])
def test_near_misses_stay_apart(other, first_seen, reason):
    me = flat(address="Flat 3, 12 Example Road, London E8 2ZZ" if reason in ("flat number", "house number")
              else "Example Road, London E8 2ZZ" if reason in ("postcode", "pins apart") else "Example Road, London E8",
              raw={"agent_ref": "ABC-123"} if reason == "agent reference" else {},
              bathrooms=1, furnished="Furnished", available_from=date(2026, 12, 1))
    assert mismatch(facts(me), facts(other, first_seen)) == reason


def test_facts_only_one_side_states_dont_count_against():
    me = facts(flat(bathrooms=1, furnished="Furnished", available_from=date(2026, 12, 1)))
    assert mismatch(me, facts(spareroom(bathrooms=0, furnished="Furnished or unfurnished",
                                        available_from=date(2026, 12, 10)))) is None
    assert dedupe.furnishing("Part furnished") is None and dedupe.furnishing("Unfurnished") == "unfurnished"


def test_rooms_need_more_than_a_shared_pin():
    # A house share often lets several identical rooms at one rent: one pin, one price, different rooms.
    a = flat(kind="room", ensuite=True, address="Example Road, London E8 2ZZ")
    assert mismatch(facts(a), facts(spareroom(kind="room"))) == "location not confirmed"
    assert mismatch(facts(a), facts(flat("zoopla", kind="room", address="Example Road, E8 2ZZ"))) is None
    assert mismatch(facts(a), facts(flat("zoopla", kind="room", ensuite=False, address="Example Road, E8 2ZZ"))) \
        == "en-suite"


CENTRE = dict(lat=51.5460, lng=-0.0750, location_approx=True)  # E8's centre, as email alert listings get it


def alert_flat(source="zoopla", sid="5", **kw) -> Listing:
    """A listing from an email alert: district only, located at the district's centre."""
    return flat(source, sid, **(dict(address="Example Road, E8") | CENTRE | kw))


def test_a_district_centre_is_never_evidence_of_one_flat():
    # Every district-only listing in E8 sits on the same point: same price and beds prove nothing.
    assert mismatch(facts(alert_flat()), facts(alert_flat("openrent", "7"))) == "location not confirmed"
    assert not dedupe.precise(facts(alert_flat()))  # four decimals, but not the home's pin
    # A precise pin that happens to sit on the district centre isn't a match either.
    assert mismatch(facts(flat(lat=51.54601, lng=-0.07501)), facts(alert_flat())) == "location not confirmed"
    # Nor is a centre km from the true spot a contradiction: the outcodes are what must agree.
    assert mismatch(facts(flat(lat=51.5600, lng=-0.0600, raw={"agent_ref": "abcd0012345"})),
                    facts(alert_flat(raw={"agent_ref": "ABCD0012345"}))) is None
    assert mismatch(facts(flat()), facts(alert_flat(outcode="E9", address="Example Road, E9"))) == "outcode"


def test_alert_flats_merge_on_agent_reference_or_full_postcode(conn):
    from househunter.alerts import cards, zoopla
    from tests.alert_mail import zoopla_card, zoopla_html
    html = zoopla_html([zoopla_card("99000901", "&pound;1,500 pcm", "1 bed flat to rent",
                                    "abcd0012345, Example Road, London E8")])
    [z], _ = zoopla.parse(cards.Bodies(html, None), T0)
    z.lat, z.lng, z.location_approx = CENTRE["lat"], CENTRE["lng"], True
    assert z.raw["agent_ref"] == "abcd0012345" and facts(z).agent_ref == "ABCD0012345"  # the key dedupe reads
    rm = flat(lat=51.5600, lng=-0.0600, raw={"agent_ref": "ABCD-0012345"})  # 2km from the centre
    # Two other district-only ads at the same rent, one per site: never merged with each other or the pair.
    other = [alert_flat("openrent", "7", price_amount=1800), alert_flat("spareroom", "8", price_amount=1800)]
    store(conn, z, rm, *other)
    assert dedupe.link_pending(conn) == 1
    assert groups(conn) == [{"rightmove:1", "zoopla:99000901"}]

    store(conn, flat("openrent", "9", price_amount=2200, address="Example Road, London E8 2ZZ", **CENTRE),
          flat("rightmove", "3", price_amount=2200, address="Example Road, E8 2ZZ"))
    assert dedupe.link_pending(conn) == 1
    assert {"openrent:9", "rightmove:3"} in groups(conn)


def test_streets_and_postcodes_are_read_from_addresses():
    assert streets("Flat 2, 12 Example Rd, London E8") == {"example road": "12"}
    assert streets("Sample Court, Example Road, E8") == {"example road": None}  # "court": a block, not a street
    assert streets("St Agnes Place, London SE11") == {"agnes place": None}
    assert streets("Dalston") == {}
    assert dedupe.postcode("Example Road, London e8 2zz") == "E8 2ZZ"
    assert dedupe.postcode("Example Road, London E8") is None


# ── Database ──────────────────────────────────────────────────────────────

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


def store(conn, *listings: Listing, first_seen: datetime | None = None) -> None:
    for lst in listings:
        db.upsert(conn, lst, None, None)
        if first_seen:
            conn.execute("update listings set first_seen_at = %s where id = %s", (first_seen, lst.id))


def groups(conn) -> list[set[str]]:
    rows = conn.execute("select group_id, array_agg(id order by id) as ids from listings "
                        "where group_id is not null group by group_id order by 2")
    return [set(r["ids"]) for r in rows]


def profile(conn, criteria: dict | None = None, email: str | None = "me@example.com") -> int:
    return conn.execute("insert into profiles (name, email, criteria) values ('Flats', %s, %s) returning id",
                        (email, json.dumps(criteria or {"kinds": ["whole"]}))).fetchone()["id"]


def test_backfill_groups_copies_once_and_rechecks_on_new_sightings(conn):
    store(conn, flat(), spareroom(), flat("zoopla", "5", price_amount=1505),
          flat("rightmove", "2", bedrooms=2, price_amount=1505))  # same block, but a 2 bed: a different flat
    assert dedupe.link_pending(conn) == 2
    assert groups(conn) == [{"rightmove:1", "spareroom:9", "zoopla:5"}]
    assert dedupe.link_pending(conn) == 0  # nothing new sighted: nothing re-checked

    # A new copy on another site is checked when it arrives, and joins the group.
    store(conn, flat("openrent", "7", address="12 Example Road, E8"))
    assert dedupe.link_pending(conn) == 1
    assert groups(conn) == [{"openrent:7", "rightmove:1", "spareroom:9", "zoopla:5"}]
    # Re-sighting a member re-checks it, and changes nothing.
    db.touch(conn, flat())
    assert dedupe.link_pending(conn) == 0 and len(groups(conn)) == 1


def test_two_look_alikes_on_one_site_block_the_merge(conn):
    # Two identical 1 beds in one block, both on Rightmove: the SpareRoom ad could be either.
    store(conn, flat(), flat("rightmove", "2", lat=51.546150), spareroom())
    dedupe.link_pending(conn)
    assert groups(conn) == []
    # The other way round: one Rightmove ad, two SpareRoom ads that both look like it.
    conn.execute("delete from listings")
    store(conn, flat(), spareroom(), spareroom("10", lat=51.546180))
    dedupe.link_pending(conn)
    assert groups(conn) == []


def test_a_group_never_holds_two_listings_from_one_site(conn):
    store(conn, flat(), spareroom(), flat("zoopla", "5"), spareroom("10", lat=51.546180))
    conn.execute("update listings set group_id = 1 where id in ('rightmove:1', 'spareroom:9')")
    conn.execute("update listings set group_id = 2 where id in ('zoopla:5', 'spareroom:10')")
    assert dedupe.join(conn, "rightmove:1", "zoopla:5") == 0


def test_a_new_copy_must_fit_every_member(conn):
    # £1,500 and £1,512 fit (£15 tolerance), and so do £1,512 and £1,524, but £1,500 and £1,524 don't.
    store(conn, flat(), spareroom(price_amount=1512, price_period="pcm"))
    dedupe.link_pending(conn)
    store(conn, flat("zoopla", "5", price_amount=1524))
    dedupe.link_pending(conn)
    assert groups(conn) == [{"rightmove:1", "spareroom:9"}]
    # The look-alike rule already keeps the new ad out above; join's own check must hold on its own too.
    assert dedupe.join(conn, "zoopla:5", "spareroom:9") == 0
    assert groups(conn) == [{"rightmove:1", "spareroom:9"}]


NOW = datetime.now(timezone.utc)


def test_listings_first_seen_weeks_apart_stay_apart(conn):
    store(conn, flat(), first_seen=NOW - timedelta(days=45))
    store(conn, spareroom(), first_seen=NOW - timedelta(days=5))
    dedupe.link_pending(conn)
    assert groups(conn) == []


def test_a_look_alike_not_sighted_for_months_still_blocks_the_merge(conn):
    # Two identical 1 beds on Rightmove and one SpareRoom ad that could be either, all listed months ago.
    # One Rightmove ad and the SpareRoom ad are featured, so every poll re-sights them; the twin was last
    # sighted when it was new. It still counts as a look-alike.
    store(conn, flat(), flat("rightmove", "2", lat=51.546150), spareroom())
    conn.execute("update listings set first_seen_at = now() - interval '95 days', last_seen_at = now()")
    conn.execute("update listings set first_seen_at = now() - interval '100 days', "
                 "last_seen_at = now() - interval '100 days' where id = 'rightmove:2'")
    dedupe.link_pending(conn)
    assert groups(conn) == []


def test_split_stays_split(conn):
    pid = profile(conn)
    store(conn, flat(), spareroom(), flat("zoopla", "5"))
    for lid in ("rightmove:1", "spareroom:9"):
        db.record_match(conn, pid, lid, [])
    dedupe.link_pending(conn)
    assert digest.send_digests(conn, "bot@example.com", lambda m: None, TODAY)  # one item for the flat
    conn.execute("update matches set state = 'hidden'")
    conn.execute("select split_listing('spareroom:9')")
    assert groups(conn) == [{"rightmove:1", "zoopla:5"}]
    # Which copy the user acted on can't be told apart, so both keep the group's state, side by side.
    assert {r["state"] for r in conn.execute("select state from matches")} == {"hidden"}
    conn.execute("select split_listing('zoopla:5')")  # the last pair: nobody left in the group
    assert groups(conn) == []
    assert conn.execute("select count(*) from listing_splits").fetchone()["count"] == 3
    for lst in (flat(), spareroom(), flat("zoopla", "5")):
        db.touch(conn, lst)
    assert dedupe.link_pending(conn) == 0 and groups(conn) == []
    conn.execute("select split_listing('rightmove:1')")  # not in a group: no-op


def test_a_listing_like_both_halves_of_a_split_joins_neither(conn):
    store(conn, flat(), spareroom())
    dedupe.link_pending(conn)
    conn.execute("select split_listing('spareroom:9')")
    store(conn, flat("zoopla", "5"))  # looks like both; the user said those two are different flats
    db.touch(conn, flat())  # and the split listing is re-sighted in the same poll, so it's checked too
    dedupe.link_pending(conn)
    assert groups(conn) == []


def test_an_ad_that_fits_two_different_flats_joins_neither(conn):
    # Flat 2 and Flat 3 at one address and rent; a third site's ad without a flat number could be either.
    store(conn, flat(address="Flat 2, Example Road, London E8"), spareroom(address="Flat 3, Example Road, E8"),
          flat("zoopla", "5"))
    dedupe.link_pending(conn)
    assert groups(conn) == []


def test_review_state_spreads_across_the_group(conn):
    pid = profile(conn)
    store(conn, flat(), spareroom(), flat("zoopla", "5"))
    db.record_match(conn, pid, "rightmove:1", [])
    db.record_match(conn, pid, "spareroom:9", [])
    conn.execute("update matches set state = 'hidden' where listing_id = 'rightmove:1'")
    dedupe.link_pending(conn)
    states = {r["listing_id"]: r["state"] for r in conn.execute("select listing_id, state from matches")}
    assert states == {"rightmove:1": "hidden", "spareroom:9": "hidden"}
    # A copy that starts matching later starts hidden too; the user's state on it is kept on refresh.
    db.record_match(conn, pid, "zoopla:5", ["station"])
    db.record_match(conn, pid, "zoopla:5", [])
    assert conn.execute("select state, unverified from matches where listing_id = 'zoopla:5'").fetchone() == \
        {"state": "hidden", "unverified": []}


def test_shortlist_beats_hide_when_copies_disagree(conn):
    pid = profile(conn)
    store(conn, flat(), spareroom())
    for lid, state in [("rightmove:1", "hidden"), ("spareroom:9", "shortlisted")]:
        db.record_match(conn, pid, lid, [])
        conn.execute("update matches set state = %s where listing_id = %s", (state, lid))
    dedupe.link_pending(conn)
    assert {r["state"] for r in conn.execute("select state from matches")} == {"shortlisted"}


TODAY = date(2026, 11, 28)


def test_digest_sends_a_flat_once_with_every_site(conn):
    pid = profile(conn)
    store(conn, flat(), spareroom(), flat("rightmove", "2", bedrooms=2, price_amount=2100))
    for lid in ("rightmove:1", "spareroom:9", "rightmove:2"):
        db.record_match(conn, pid, lid, [])
    dedupe.link_pending(conn)

    sent = []
    assert digest.send_digests(conn, "bot@example.com", sent.append, TODAY)
    [msg] = sent
    assert msg["Subject"] == "Flats: 2 new matches, from £1,499 pcm"
    text = msg.get_body(("plain",)).get_content()
    assert "SpareRoom: https://example.com/spareroom/9" in text  # the cheaper copy leads
    assert "Also on Rightmove (£1,500): https://example.com/rightmove/1" in text
    assert 'Also on Rightmove (£1,500)</a>' in msg.get_body(("html",)).get_content()
    assert conn.execute("select count(*) from matches where notified_at is null").fetchone()["count"] == 0

    # Another site's copy turns up after the email went: it isn't sent again.
    store(conn, flat("zoopla", "5"))
    db.record_match(conn, pid, "zoopla:5", [])
    dedupe.link_pending(conn)
    assert digest.pending(conn, pid) == []


def test_digest_places_a_flat_by_its_precise_copy(conn):
    pid = profile(conn)
    alert = alert_flat(price_amount=1490, raw={"agent_ref": "AB1234"})  # cheaper, so it leads the item
    db.upsert(conn, alert, {"name": "Centre Station", "modes": ["bus"]}, 900)
    db.upsert(conn, flat(raw={"agent_ref": "AB1234"}), {"name": "Dalston Junction", "modes": ["overground"]}, 300)
    for lid in ("zoopla:5", "rightmove:1"):
        db.record_match(conn, pid, lid, [])
    dedupe.link_pending(conn)
    [item] = digest.pending(conn, pid)
    assert item.listing.id == "zoopla:5" and not item.listing.location_approx
    assert (item.listing.lat, item.listing.lng) == (51.546123, -0.075456)
    assert (item.station_name, item.station_m) == ("Dalston Junction", 300)
    assert "approximate location" not in digest.render_text("Flats", [item], Criteria(kinds=["whole"]), 0, TODAY)

    conn.execute("update listings set location_approx = true, lat = 51.546, lng = -0.075 where id = 'rightmove:1'")
    [item] = digest.pending(conn, pid)  # no precise copy: the lead's own centre, marked approximate
    assert item.listing.location_approx and item.station_name == "Centre Station"


def test_digest_skips_a_copy_of_a_flat_sent_before_the_groups_existed(conn):
    pid = profile(conn)
    store(conn, flat())
    db.record_match(conn, pid, "rightmove:1", [])
    digest.mark_sent(conn, pid, ["rightmove:1"])
    store(conn, spareroom())
    db.record_match(conn, pid, "spareroom:9", [])
    assert [i.listing.id for i in digest.pending(conn, pid)] == ["spareroom:9"]  # not known to be a copy yet
    dedupe.link_pending(conn)
    assert digest.pending(conn, pid) == []


def test_a_flat_stays_sent_when_the_sent_copy_stops_matching(conn):
    pid = profile(conn)
    store(conn, flat())
    db.record_match(conn, pid, "rightmove:1", [])
    digest.mark_sent(conn, pid, ["rightmove:1"])
    store(conn, spareroom(), flat("zoopla", "5"))
    db.record_match(conn, pid, "spareroom:9", [])  # matched before the merge
    dedupe.link_pending(conn)
    db.record_match(conn, pid, "zoopla:5", [])  # matched after it
    db.remove_match(conn, pid, "rightmove:1")  # e.g. the profile was tightened
    assert digest.pending(conn, pid) == []


class FakePlanner:
    def __init__(self):
        self.calls = 0

    def commute(self, lat, lng, dest, day):
        self.calls += 1
        return Commute(30, "Victoria line")


WORK = Destination("Work", 51.5, -0.1, 40)


def test_commute_lookup_is_shared_by_copies_at_one_spot(conn):
    crit = {"kinds": ["whole"], "commutes": [{"label": "Work", "lat": WORK.lat, "lng": WORK.lng, "max_minutes": 40}]}
    pid = profile(conn, crit)
    # One flat on two sites, ~9m apart; another on two sites with one postcode but rough pins ~300m apart.
    near = [flat(), spareroom()]
    far = [flat("rightmove", "2", price_amount=2000, address="Other Road, London E8 3YY", lat=51.55, lng=-0.06),
           flat("zoopla", "6", price_amount=2000, address="Other Road, E8 3YY", lat=51.553, lng=-0.06)]
    store(conn, *near, *far)
    for lst in near + far:
        db.record_match(conn, pid, lst.id, ["commute"])
    dedupe.link_pending(conn)
    assert len(groups(conn)) == 2

    planner = FakePlanner()
    refresh_commutes(conn, [Profile(pid, "Flats", Criteria.from_dict(crit))], planner)
    assert planner.calls == 3  # the far-apart pair gets a lookup each
    got = db.commutes_for(conn, [lst.id for lst in near + far])
    assert all(got[lst.id][WORK.key]["minutes"] == 30 for lst in near + far)


def test_a_reused_commute_over_the_limit_drops_the_copy_too(conn):
    crit = {"kinds": ["whole"], "commutes": [{"label": "Work", "lat": WORK.lat, "lng": WORK.lng, "max_minutes": 40}]}
    pid = profile(conn, crit)
    store(conn, flat())
    db.save_commute(conn, "rightmove:1", WORK.key, 70, "Victoria line")  # too far: its match was dropped
    store(conn, spareroom())
    db.record_match(conn, pid, "spareroom:9", ["commute"])
    dedupe.link_pending(conn)
    planner = FakePlanner()
    refresh_commutes(conn, [Profile(pid, "Flats", Criteria.from_dict(crit))], planner)
    assert planner.calls == 0 and db.profile_matches(conn, pid) == {}


def test_commutes_are_never_copied_from_or_to_a_district_centre(conn):
    crit = {"kinds": ["whole"], "commutes": [{"label": "Work", "lat": WORK.lat, "lng": WORK.lng, "max_minutes": 40}]}
    pid = profile(conn, crit)
    # One flat: a precise pin ~30m from the district centre the alert copy was put on.
    store(conn, flat(lat=51.54625, lng=-0.07500, raw={"agent_ref": "AB1234"}),
          alert_flat(raw={"agent_ref": "AB1234"}))
    for lid in ("rightmove:1", "zoopla:5"):
        db.record_match(conn, pid, lid, ["commute"])
    dedupe.link_pending(conn)
    assert groups(conn) == [{"rightmove:1", "zoopla:5"}]
    db.save_commute(conn, "rightmove:1", WORK.key, 30, "Victoria line")
    assert dedupe.reuse_commutes(conn, "zoopla:5") == 0
    conn.execute("delete from commutes")
    db.save_commute(conn, "zoopla:5", WORK.key, 30, "Victoria line")
    assert dedupe.reuse_commutes(conn, "rightmove:1") == 0

    conn.execute("delete from commutes")
    planner = FakePlanner()
    refresh_commutes(conn, [Profile(pid, "Flats", Criteria.from_dict(crit))], planner)
    assert planner.calls == 2  # each copy is looked up from its own point
