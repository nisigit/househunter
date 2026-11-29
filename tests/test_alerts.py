"""Alert-email ingestion: parsers on synthetic mails, sender checks, IMAP checkpointing, geocoding."""

import base64
import email
import logging
import tracemalloc
import zlib
from datetime import date, datetime, timezone
from email import policy
from urllib.parse import quote

import httpx
import pytest

from househunter import alerts
from househunter.alerts import cards, mailbox, openrent, zoopla
from househunter.alerts.mailbox import Checkpoint
from househunter.commute import Destination
from househunter.geo import distance_to_ring_m
from househunter.matching import Area, Criteria, match
from househunter.models import Listing
from househunter.postcodes import Geocoder, Unavailable, full_postcode
from tests.alert_mail import (FakeIMAP, mail, openrent_card, openrent_html, openrent_mail, openrent_plain,
                              zoopla_card, zoopla_html, zoopla_mail, ZOOPLA_PLAIN, SENT)


def body(raw: bytes) -> cards.Bodies:
    return cards.bodies(email.message_from_bytes(raw, policy=policy.default))


# ── Zoopla ──────────────────────────────────────────────────────────────────

def test_zoopla_cards_from_html():
    raw = zoopla_mail([
        zoopla_card("99000001", "&pound;1,950 pcm (&pound;450 pw)", "2 bed flat to rent", "Lantern Row, London E8"),
        zoopla_card("99000002", "&pound;450.38", "3 bed end terrace to rent", "abcd0012345, Quill Street, Hackney, E9"),
        zoopla_card("99000003", "&pound;1,300 pcm", "Studio to rent", "Example Court, N1 7ZZ"),
        zoopla_card("99000004", "&pound;900 pcm", "Room to rent", "Testbed Road, London E5"),
        zoopla_card("99000010", "&pound;450.00", "1 bed flat to rent", "Lantern Row, E8"),
    ])
    found, skipped = zoopla.parse(body(raw), SENT)
    assert skipped == 0
    flat, weekly, studio, room, round_weekly = found
    assert (flat.id, flat.url) == ("zoopla:99000001", "https://www.zoopla.co.uk/to-rent/details/99000001/")
    assert (flat.kind, flat.price_pcm, flat.price_period, flat.bedrooms, flat.property_type) == \
        ("whole", 1950, "pcm", 2, "flat")
    assert (flat.address, flat.outcode, flat.title) == ("Lantern Row, London E8", "E8", "2 bed flat")
    assert flat.image_url == "https://lid.zoocdn.com/645/430/99000001aa11bb22.jpg"  # the photo, not the agent logo
    assert flat.listed_at == SENT and flat.raw["reduced"] is False
    # A bare price with pence is Zoopla's weekly figure; the agent reference is not part of the address.
    assert (weekly.price_period, weekly.price_pcm, weekly.bedrooms) == ("pw", 1952, 3)
    assert (weekly.address, weekly.property_type) == ("Quill Street, Hackney, E9", "end terrace")
    assert weekly.raw["agent_ref"] == "abcd0012345" and "agent_ref" not in flat.raw  # for duplicate detection
    assert (studio.bedrooms, studio.outcode) == (0, "N1")
    assert (room.kind, room.bedrooms, room.price_pcm) == ("room", None, 900)
    assert (round_weekly.price_period, round_weekly.price_pcm) == ("pw", 1950)  # pence shown, even if zero


def test_zoopla_price_reduced_and_missing_fields():
    raw = zoopla_mail([
        zoopla_card("99000005", "&pound;2,100 pcm (&pound;484.62 pw)", "1 bed flat to rent", "Lantern Row, E8",
                    reduced="Reduced by &pound;23.08 pw"),
        zoopla_card("99000006", "", "2 bed flat to rent", "Quill Street, E9"),      # no price: skipped
        zoopla_card("99000007", "&pound;1,700 pcm", "", ""),                         # no headline or address
    ])
    found, skipped = zoopla.parse(body(raw), SENT)
    assert skipped == 1
    reduced, bare = found
    assert reduced.price_pcm == 2100 and reduced.raw["reduced"] is True and reduced.listed_at is None
    assert (bare.bedrooms, bare.address, bare.outcode, bare.title, bare.kind) == (None, None, None, "Property", "whole")
    # The footer's company address isn't mistaken for the last card's address.
    assert "SE1" not in repr(bare)


def _summary(found):
    return [(lst.source_id, lst.price_pcm, lst.bedrooms, lst.address, (lst.image_url or "")[-12:]) for lst in found]


def test_details_stay_with_their_own_card_in_other_layouts():
    def above(id_, price, headline, address, photo_linked=True):
        img = f'<img src="https://lid.zoocdn.com/1/2/{id_}.jpg">'
        return (f"<tr><td>{'' if photo_linked else img}<h3>{price}</h3><p><strong>{headline}</strong><br>{address}</p>"
                f'<a href="https://www.zoopla.co.uk/to-rent/details/{id_}/">'
                f"{img if photo_linked else ''} View property details</a></td></tr>")
    want = [("99000401", 1000, 1, "Alpha Row, E8", "99000401.jpg"), ("99000402", 2000, 2, "Beta Row, N1", "99000402.jpg")]
    cards_above = [above("99000401", "&pound;1,000 pcm", "1 bed flat to rent", "Alpha Row, E8"),
                   above("99000402", "&pound;2,000 pcm", "2 bed flat to rent", "Beta Row, N1")]
    # Details above the link; with a stray price after the last card and one in the header; unlinked photos.
    for html in (zoopla_html(cards_above),
                 zoopla_html(cards_above + ["<tr><td><p>Similar homes from &pound;900 pcm</p></td></tr>"],
                             heading="Homes up to &pound;2,500 pcm"),
                 zoopla_html([above("99000401", "&pound;1,000 pcm", "1 bed flat to rent", "Alpha Row, E8", False),
                              above("99000402", "&pound;2,000 pcm", "2 bed flat to rent", "Beta Row, N1", False)])):
        assert _summary(zoopla.parse(cards.Bodies(html, None), SENT)[0]) == want

    # Details in a row of their own, apart from the link: skipped (and so reported), never mixed up.
    split = "".join(f'<tr><td><a href="https://www.zoopla.co.uk/to-rent/details/{i}/">View</a></td></tr>'
                    f"<tr><td><h3>&pound;{p} pcm</h3></td></tr>" for i, p in (("99000403", "1,100"), ("99000404", "1,200")))
    assert zoopla.parse(cards.Bodies(zoopla_html([split]), None), SENT) == ([], 2)

    # Plain text with the details above the links can't be split safely, so it yields nothing.
    plain = ("New properties\n2 Bed Flat, Alpha Row, E8 - £1,500\nView ( https://www.openrent.co.uk/99000405 )\n"
             "1 Bed Flat, Beta Row, N1 - £1,100\nView ( https://www.openrent.co.uk/99000406 )\n"
             "Your saved search criteria Price: £1000 - £2500 / month")
    assert openrent.parse(cards.Bodies(None, plain), SENT) == ([], 0)


def test_zoopla_plain_part_alone_has_no_listings():
    assert zoopla.parse(cards.Bodies(None, ZOOPLA_PLAIN), SENT) == ([], 0)


def test_tracking_wrapped_links_are_unwrapped():
    target = "https://www.zoopla.co.uk/to-rent/details/99000008/?utm_source=alert"
    token = base64.urlsafe_b64encode(zlib.compress(f"l={quote(target, safe='')}&r=someone".encode())).decode()
    wrapped = [
        f"https://click.tracker.example/redirect?id=1&amp;url={quote(target, safe='')}",
        f"https://email.tracker.example/c/{token.rstrip('=')}",
        f"https://links.tracker.example/ls/{quote(target, safe='')}/2",
        "https://t.tracker.example/r/" + base64.urlsafe_b64encode(target.encode()).decode().rstrip("="),
    ]
    for href in wrapped:
        [lst], _ = zoopla.parse(body(zoopla_mail([zoopla_card("99000008", "&pound;1,500 pcm", "1 bed flat to rent",
                                                              "Lantern Row, E8", href=href)])), SENT)
        assert lst.id == "zoopla:99000008", href
    opaque = "https://mns.tracker.example/click/2/ab12/9f8e7d6c5b4a39281706f5e4d3c2b1a0"
    assert cards.unwrap(opaque) == opaque  # not followed
    assert zoopla.parse(body(zoopla_mail([zoopla_card("99000009", "&pound;1 pcm", "1 bed flat to rent", "E8",
                                                      href=opaque)])), SENT) == ([], 0)


def test_prices_and_periods():
    def read(line):
        return [(p.amount, p.period, p.pence) for p in cards.prices(line)]
    assert read("£1,950 pcm (£450 pw)") == [(1950, "pcm", False), (450, "pw", False)]
    assert read("£450.00") == [(450, None, True)]
    assert read("£1,950 per calendar month") == [(1950, "pcm", False)]
    assert read("£24,000 pa") == [(24000, "pa", False)]
    assert read("£1,950 parking included") == [(1950, None, False)]  # "pa" only as a whole word
    assert read("£1,950pcm") == [(1950, "pcm", False)]
    assert read("£2,500,000 or £1,800 pcm") == [(1800, "pcm", False)]  # not a rent: ignored, can't overflow


def test_compressed_tracking_token_is_bounded():
    target = "https://www.zoopla.co.uk/to-rent/details/99000015/"
    bomb = zlib.compress(f"l={quote(target, safe='')}&pad=".encode() + b"A" * 50_000_000)
    href = "https://email.tracker.example/c/" + base64.urlsafe_b64encode(bomb).decode().rstrip("=")
    tracemalloc.start()
    try:
        assert cards.unwrap(href) == target
        assert tracemalloc.get_traced_memory()[1] < 5_000_000  # never inflated to its 50MB
    finally:
        tracemalloc.stop()


# ── OpenRent ────────────────────────────────────────────────────────────────

OPENRENT_CARDS = [
    ("9900001", "2 Bed Flat, Lantern Row, Hackney, E8 - £1,950"),
    ("9900002", "Studio Flat, Quill Street, N1 7ZZ - £1,250"),
    ("9900003", "Room in a Shared House, Testbed Road, E5 - £850"),
]


def test_openrent_cards_from_html():
    found, skipped = openrent.parse(body(openrent_mail(OPENRENT_CARDS)), SENT)
    assert skipped == 0
    flat, studio, room = found
    assert (flat.id, flat.url, flat.price_pcm, flat.price_period) == \
        ("openrent:9900001", "https://www.openrent.co.uk/9900001", 1950, "pcm")
    assert (flat.kind, flat.bedrooms, flat.property_type, flat.title) == ("whole", 2, "Flat", "2 Bed Flat")
    assert (flat.address, flat.outcode) == ("Lantern Row, Hackney, E8", "E8")
    assert flat.image_url.startswith("https://imagescdn.openrent.co.uk/listings/")
    assert (studio.bedrooms, studio.address, studio.outcode) == (0, "Quill Street, N1 7ZZ", "N1")
    assert (room.kind, room.bedrooms, room.price_pcm, room.property_type) == ("room", None, 850, "room")


def test_openrent_plain_text_only():
    found, _ = openrent.parse(cards.Bodies(None, openrent_plain(OPENRENT_CARDS)), SENT)
    assert [(lst.source_id, lst.price_pcm, lst.bedrooms, lst.address) for lst in found] == [
        ("9900001", 1950, 2, "Lantern Row, Hackney, E8"),
        ("9900002", 1250, 0, "Quill Street, N1 7ZZ"),
        ("9900003", 850, None, "Testbed Road, E5"),
    ]
    assert found[0].image_url is None


def test_openrent_other_layout_never_takes_the_search_criteria_price():
    html = openrent_html([openrent_card("9900004", "Lantern Row, E8"), openrent_card("9900005", "Lovely home")])
    found, skipped = openrent.parse(cards.Bodies(html, None), SENT)
    assert found == [] and skipped == 2  # no listing price: the footer's "£1000 - £2500 / month" isn't one
    html = openrent_html([openrent_card("9900006", "1 Bed Flat")]).replace(
        "View Property", "£1,400 per month · Lantern Row, E8 · View Property")
    [lst], _ = openrent.parse(cards.Bodies(html, None), SENT)
    assert (lst.price_pcm, lst.bedrooms) == (1400, 1)


def test_openrent_long_links():
    href = "https://www.openrent.co.uk/property-to-rent/london/2-bed-flat-lantern-row-e8/9900007?utm_campaign=x"
    html = openrent_html([openrent_card("9900007", "2 Bed Flat, Lantern Row, E8 - £1,800", href=href)])
    [lst], _ = openrent.parse(cards.Bodies(html, None), SENT)
    assert lst.id == "openrent:9900007" and lst.url == "https://www.openrent.co.uk/9900007"


# ── Senders ─────────────────────────────────────────────────────────────────

def msg(raw: bytes):
    return email.message_from_bytes(raw, policy=policy.default)


def test_authentication_results():
    z = ("zoopla.co.uk",)
    assert mailbox.authenticated(msg(zoopla_mail([])), z)
    dkim_only = "mx.google.com; dkim=pass header.i=@comms-2.zoopla.co.uk header.s=s1; spf=softfail; dmarc=none"
    assert mailbox.authenticated(msg(zoopla_mail([], auth=dkim_only)), z)
    assert not mailbox.authenticated(msg(zoopla_mail([], auth=None)), z)
    failed = "mx.google.com; dkim=fail header.i=@zoopla.co.uk; dmarc=fail (p=REJECT) header.from=zoopla.co.uk"
    assert not mailbox.authenticated(msg(zoopla_mail([], auth=failed)), z)
    lookalike = "mx.google.com; dkim=pass header.i=@notzoopla.co.uk; dmarc=pass header.from=notzoopla.co.uk"
    assert not mailbox.authenticated(msg(zoopla_mail([], auth=lookalike)), z)
    # A sender can add its own Authentication-Results, but only below the receiving server's (topmost) one.
    spoof = msg(mail("propertyalerts@zoopla.co.uk", zoopla_html([]), None, auth=failed))
    spoof["Authentication-Results"] = "mx.google.com; dmarc=pass header.from=zoopla.co.uk"
    assert not mailbox.authenticated(spoof, z)
    # The sender chooses its envelope address, which the receiving server quotes in the SPF comment and in
    # smtp.mailfrom: text there that looks like a DKIM or DMARC pass must not count.
    bounce = "dkim=pass.header.d=zoopla.co.uk@attacker.example"
    injected = (f"mx.google.com; dkim=pass header.i=@attacker.example header.s=s1 header.b=x; spf=pass "
                f"(google.com: domain of {bounce} designates 192.0.2.1 as permitted sender; dmarc=pass "
                f"header.from=zoopla.co.uk) smtp.mailfrom={bounce}; dmarc=fail (p=REJECT) header.from=zoopla.co.uk")
    assert not mailbox.authenticated(msg(zoopla_mail([], auth=injected)), z)
    quoted = ('mx.google.com; spf=pass smtp.mailfrom="x; dkim=pass header.d=zoopla.co.uk"@attacker.example; '
              "dmarc=fail header.from=zoopla.co.uk")
    assert not mailbox.authenticated(msg(zoopla_mail([], auth=quoted)), z)
    spaced = "mx.google.com; dkim = pass (good signature) header.d=zoopla.co.uk"
    assert mailbox.authenticated(msg(zoopla_mail([], auth=spaced)), z)


def test_sender_domains():
    z = ("zoopla.co.uk",)
    assert mailbox.from_domain(msg(zoopla_mail([])), z) == "propertyalerts"
    assert mailbox.from_domain(msg(mail("news@email.zoopla.co.uk", "<p>Tips</p>", None)), z) == "news"
    assert mailbox.from_domain(msg(mail("alerts@zoopla.co.uk.example.net", "<p>x</p>", None)), z) is None
    assert mailbox.from_domain(msg(mail("alerts@evilzoopla.co.uk", "<p>x</p>", None)), z) is None


def test_settings_from_env():
    assert alerts.Settings.from_env({}) is None
    assert alerts.Settings.from_env({"GMAIL_ADDRESS": "a@example.invalid", "GMAIL_APP_PASSWORD": ""}) is None
    s = alerts.Settings.from_env({"GMAIL_ADDRESS": "a@example.invalid", "GMAIL_APP_PASSWORD": "pw"})
    assert (s.address, s.host, s.folder, s.lookback_days) == ("a@example.invalid", "imap.gmail.com", "INBOX", 14)
    s = alerts.Settings.from_env({"GMAIL_ADDRESS": "a@example.invalid", "GMAIL_APP_PASSWORD": "pw",
                                  "ALERTS_IMAP_ADDRESS": "b@example.invalid", "ALERTS_IMAP_PASSWORD": "pw2",
                                  "ALERTS_IMAP_HOST": "imap.example.invalid", "ALERTS_IMAP_FOLDER": "Alerts",
                                  "ALERTS_LOOKBACK_DAYS": "3"})
    assert (s.address, s.password, s.host, s.folder, s.lookback_days) == \
        ("b@example.invalid", "pw2", "imap.example.invalid", "Alerts", 3)
    # A separate mailbox never borrows the Gmail password.
    assert alerts.Settings.from_env({"GMAIL_ADDRESS": "a@example.invalid", "GMAIL_APP_PASSWORD": "pw",
                                     "ALERTS_IMAP_ADDRESS": "b@example.invalid"}) is None
    assert "example" not in s.key and len(s.key) == 16
    bad = alerts.Settings.from_env({"GMAIL_ADDRESS": "a@example.invalid", "GMAIL_APP_PASSWORD": "pw",
                                    "ALERTS_LOOKBACK_DAYS": "two weeks"})
    assert bad.lookback_days == 14  # a typo doesn't stop the poll


# ── Mailbox reading and checkpoints ─────────────────────────────────────────

SETTINGS = alerts.Settings("inbox@example.invalid", "pw")


class StubGeocoder:
    def __init__(self, fail: bool = False):
        self.fail, self.calls = fail, []

    def postcode(self, pc):
        self.calls.append(pc)
        if self.fail:
            raise Unavailable("ConnectError")
        return (51.5301, -0.1001)

    def outcode(self, oc):
        self.calls.append(oc)
        if self.fail:
            raise Unavailable("ConnectError")
        return (51.5460, -0.0750)


def source(imap: FakeIMAP, name="zoopla", checkpoints=None, geocoder=None) -> alerts.AlertSource:
    return alerts.AlertSource(name, SETTINGS, checkpoints or alerts.MemoryCheckpoints(), geocoder or StubGeocoder(),
                              connect=imap, today=date(2026, 11, 28))


def card(i, price="&pound;1,500 pcm", headline="1 bed flat to rent", address="Lantern Row, E8", **kw):
    return zoopla_card(str(i), price, headline, address, **kw)


def ids(listings) -> list[str]:
    return sorted(lst.source_id for lst in listings)


def test_reads_each_mail_once_and_read_only():
    imap = FakeIMAP({
        101: zoopla_mail([card(99000011), card(99000012)]),
        102: openrent_mail([("9900011", "1 Bed Flat, Quill Street, E9 - £1,400")]),
        103: mail("someone@example.invalid", "<p>hello</p>", None),
    })
    cps = alerts.MemoryCheckpoints()
    src = source(imap, checkpoints=cps)
    assert ids(src.collect(None, None, lambda _: False)) == ["99000011", "99000012"]
    assert cps.get("zoopla", SETTINGS.key) == Checkpoint(7, 101)
    assert ids(source(imap, "openrent", cps).collect(None, None, lambda _: False)) == ["9900011"]

    # Nothing new: nothing fetched (the server still answers "102:*" with 101, which is filtered out).
    imap.calls.clear()
    assert list(source(imap, checkpoints=cps).collect(None, None, lambda _: False)) == []
    assert not [c for c in imap.calls if c[:2] == ("uid", "FETCH")]

    imap.messages[104] = zoopla_mail([card(99000013)])
    assert ids(source(imap, checkpoints=cps).collect(None, None, lambda _: False)) == ["99000013"]

    # Strictly read-only: EXAMINE, BODY.PEEK[], and no other commands.
    assert imap.readonly is True
    commands = {c[0] if c[0] != "uid" else f"uid {c[1]}" for c in imap.calls}
    assert commands <= {"connect", "login", "select", "uid SEARCH", "uid FETCH", "logout"}
    assert {c[3] for c in imap.calls if c[:2] == ("uid", "FETCH")} == \
        {"(BODY.PEEK[HEADER.FIELDS (FROM)])", "(BODY.PEEK[])"}
    search = [c for c in imap.calls if c[:2] == ("uid", "SEARCH")][-1]
    assert search[2:] == ("UID", "102:*", "SINCE", "14-Nov-2026", "FROM", '"zoopla.co.uk"')  # 14-day window


def test_other_senders_matching_the_search_are_never_fetched():
    # IMAP's FROM search also matches display names and lookalike domains: only their From header is read.
    imap = FakeIMAP({
        1: mail("friend@example.invalid", "<p>private</p>", None).replace(b"From: Alerts", b"From: zoopla.co.uk fan"),
        2: mail("alerts@notzoopla.co.uk", "<p>private</p>", None),
        3: zoopla_mail([card(99000014)]),
        4: mail("someone@zoopla.co.uk.example.net", "<p>private</p>", None),
    })
    cps = alerts.MemoryCheckpoints()
    src = source(imap, checkpoints=cps)
    assert ids(src.collect(None, None, lambda _: False)) == ["99000014"]
    assert imap.bodies_fetched == [3]
    assert cps.get("zoopla", SETTINGS.key) == Checkpoint(7, 4)  # moved past them, so they aren't searched again
    assert src.error is None


def test_new_uidvalidity_rereads_the_window():
    imap = FakeIMAP({5: zoopla_mail([card(99000021)])})
    cps = alerts.MemoryCheckpoints()
    list(source(imap, checkpoints=cps).collect(None, None, lambda _: False))
    imap.uidvalidity = 8
    assert ids(source(imap, checkpoints=cps).collect(None, None, lambda _: False)) == ["99000021"]
    assert cps.get("zoopla", SETTINGS.key) == Checkpoint(8, 5)


def test_checkpoint_waits_until_every_listing_is_consumed():
    imap = FakeIMAP({5: zoopla_mail([card(99000031), card(99000032)])})
    cps = alerts.MemoryCheckpoints()
    it = source(imap, checkpoints=cps).collect(None, None, lambda _: False)
    next(it)
    it.close()  # e.g. the database write for the first listing failed
    assert cps.get("zoopla", SETTINGS.key) is None


def test_latest_mail_wins_for_a_listing_in_several_mails():
    imap = FakeIMAP({
        1: zoopla_mail([card(99000041, price="&pound;1,600 pcm")], sent=datetime(2026, 11, 20, tzinfo=timezone.utc)),
        2: zoopla_mail([card(99000041, price="&pound;1,500 pcm", reduced="Reduced by &pound;100 pcm")]),
    })
    [lst] = source(imap).collect(None, None, lambda _: False)
    assert lst.price_pcm == 1500 and lst.raw["reduced"] is True
    assert lst.listed_at == datetime(2026, 11, 20, tzinfo=timezone.utc)  # first seen in the earlier mail

    # Dates in "-0000" (no zone) and "+0000" compare without error.
    imap = FakeIMAP({1: zoopla_mail([card(99000043)], sent=datetime(2026, 11, 20, 9, 0)),
                     2: zoopla_mail([card(99000043)])})
    [lst] = source(imap).collect(None, None, lambda _: False)
    assert lst.listed_at == datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)

    # A later card without a headline keeps the earlier description.
    imap = FakeIMAP({1: zoopla_mail([card(99000042, headline="2 bed flat to rent")]),
                     2: zoopla_mail([card(99000042, headline="")])})
    [lst] = source(imap).collect(None, None, lambda _: False)
    assert (lst.title, lst.bedrooms, lst.property_type) == ("2 bed flat", 2, "flat")


def test_unauthenticated_and_unreadable_mail_fail_the_run_but_move_on():
    imap = FakeIMAP({
        1: zoopla_mail([card(99000051)], auth=None),
        2: mail("propertyalerts@comms.zoopla.co.uk", "<p>New layout £1,500 pcm</p>", None),
        3: zoopla_mail([card(99000052)]),
        4: mail("news@email.zoopla.co.uk", "<p>Our tips: save £100 on moving</p>", None),  # not an alert
    })
    cps = alerts.MemoryCheckpoints()
    src = source(imap, checkpoints=cps)
    assert ids(src.collect(None, None, lambda _: False)) == ["99000052"]
    assert src.error == "alert mail not read: 1 failed sender checks, 1 had no listing we could parse"
    assert cps.get("zoopla", SETTINGS.key) == Checkpoint(7, 4)

    # After a fix, --reread-alerts reads the window again despite the checkpoint.
    again = source(imap, checkpoints=cps)
    again.reread = True
    assert ids(again.collect(None, None, lambda _: False)) == ["99000052"]


def test_parse_errors_report_only_their_type(monkeypatch, caplog):
    def broken(body, sent_at):
        raise ValueError("Lantern Row, E8 from propertyalerts@comms.zoopla.co.uk")
    monkeypatch.setattr(zoopla, "parse", broken)
    src = source(FakeIMAP({1: zoopla_mail([card(99000053)])}))
    assert list(src.collect(None, None, lambda _: False)) == []
    assert src.error and "Lantern" not in caplog.text and "ValueError" in caplog.text


def test_mailbox_failure_reports_only_the_exception_type():
    imap = FakeIMAP({1: zoopla_mail([card(99000061)])}, password="other")
    with pytest.raises(alerts.AlertsError) as e:
        list(source(imap).collect(None, None, lambda _: False))
    assert str(e.value) == "mailbox: OSError"
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_logs_hold_counts_only(caplog):
    imap = FakeIMAP({1: zoopla_mail([card(99000071, address="Lantern Row, London E8 3ZZ")]),
                     2: mail("propertyalerts@comms.zoopla.co.uk", "<p>New layout £1,500 pcm</p>", None)})
    caplog.set_level(logging.DEBUG)
    src = source(imap)
    list(src.collect(None, None, lambda _: False))
    text = caplog.text + "".join(str(r.args) for r in caplog.records) + src.error
    for secret in ("Lantern", "E8", "inbox@example.invalid", "propertyalerts", "zoopla.co.uk/to-rent",
                   "New listings", "pw"):
        assert secret not in text, secret
    assert "mails=2 listings=1" in text


def test_listing_without_postcode_needs_no_lookup():
    imap = FakeIMAP({1: zoopla_mail([card(99000081, address="Somewhere nice")])})
    [lst] = source(imap).collect(None, None, lambda _: False)
    assert lst.outcode is None and lst.detail_fetched  # nothing to geocode, so no "detail" pending


# ── Geocoding ───────────────────────────────────────────────────────────────

def test_full_postcode():
    assert full_postcode("Lantern Row, London e8 3zz") == "E8 3ZZ"
    assert full_postcode("Flat 2, Quill Street, N1 7ZZ, London") == "N1 7ZZ"
    assert full_postcode("Quill Street, E9") is None
    assert full_postcode(None) is None


def geocoder(handler) -> Geocoder:
    return Geocoder(httpx.Client(base_url="https://api.postcodes.io", transport=httpx.MockTransport(handler)),
                    min_interval=0)


def test_geocoder_caches_and_handles_unknowns():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path == "/postcodes/E83ZZ":
            return httpx.Response(200, json={"status": 200, "result": {"latitude": 51.54, "longitude": -0.07}})
        if req.url.path == "/outcodes/E9":
            return httpx.Response(200, json={"status": 200, "result": {"latitude": 51.55, "longitude": -0.04}})
        return httpx.Response(404, json={"status": 404, "error": "Invalid postcode"})

    g = geocoder(handler)
    assert g.postcode("E8 3ZZ") == (51.54, -0.07) and g.postcode("E8 3ZZ") == (51.54, -0.07)
    assert g.outcode("e9") == (51.55, -0.04)
    assert g.outcode("ZZ99") is None and g.outcode("ZZ99") is None
    assert g.outcode("not an outcode") is None
    assert seen == ["/postcodes/E83ZZ", "/outcodes/E9", "/outcodes/ZZ99"]


def test_geocoder_outage_raises_unavailable_without_url():
    g = geocoder(lambda req: httpx.Response(503))
    with pytest.raises(Unavailable) as e:
        g.outcode("E8")
    assert str(e.value) == "HTTP 503"

    def boom(req):
        raise httpx.ConnectError("failed to reach https://api.postcodes.io/outcodes/E8")
    with pytest.raises(Unavailable) as e:
        geocoder(boom).outcode("E8")
    assert str(e.value) == "ConnectError" and e.value.__cause__ is None


def test_geocoder_gives_up_for_the_poll_after_failures_in_a_row():
    calls = []

    def flaky(req):
        calls.append(req.url.path)
        return httpx.Response(200 if len(calls) == 2 else 503,
                              json={"result": {"latitude": 51.5, "longitude": -0.1}})

    g = geocoder(flaky)
    with pytest.raises(Unavailable):
        g.outcode("E1")
    assert g.outcode("E2") == (51.5, -0.1)  # a success resets the count
    for oc in ("E3", "E4", "E5"):
        with pytest.raises(Unavailable):
            g.outcode(oc)
    with pytest.raises(Unavailable):
        g.outcode("E6")  # down: not asked again this poll
    assert calls == ["/outcodes/E1", "/outcodes/E2", "/outcodes/E3", "/outcodes/E4", "/outcodes/E5"]
    assert g.outcode("E2") == (51.5, -0.1) and g.failures == 4  # cached answers still work


def test_enrich_precise_approximate_and_retry_later():
    def flat(address):
        return Listing(source="zoopla", source_id="1", url="u", kind="whole", title="t", price_amount=1500,
                       price_period="pcm", address=address, outcode="E8")

    src = source(FakeIMAP())
    precise = src.enrich(None, flat("Lantern Row, E8 3ZZ"))
    assert (precise.lat, precise.lng, precise.location_approx, precise.detail_fetched) == (51.5301, -0.1001, False, True)
    approx = src.enrich(None, flat("Lantern Row, E8"))
    assert (approx.lat, approx.location_approx, approx.detail_fetched) == (51.5460, True, True)
    down = source(FakeIMAP(), geocoder=StubGeocoder(fail=True)).enrich(None, flat("Lantern Row, E8"))
    assert down.lat is None and not down.detail_fetched  # retried by a later poll's catch-up

    class Broken(StubGeocoder):
        def outcode(self, oc):
            raise RuntimeError(f"unexpected reply for {oc}")
    bug = source(FakeIMAP(), geocoder=Broken()).enrich(None, flat("Lantern Row, E8"))  # doesn't raise
    assert bug.lat is None and not bug.detail_fetched


# ── Matching an approximate location ────────────────────────────────────────

def approx(**kw) -> Listing:
    d = dict(source="zoopla", source_id="1", url="u", kind="whole", title="Flat", price_amount=1800,
             price_period="pcm", bedrooms=1, lat=51.5460, lng=-0.0750, outcode="E8", location_approx=True)
    d.update(kw)
    return Listing(**d)


def test_approximate_location_is_flagged_not_trusted():
    near = Area(center=[-0.0750, 51.5550], radius_m=500)       # 1km from the district centre
    far = Area(center=[-0.0750, 51.6000], radius_m=500)        # 6km away
    assert near.contains(approx()) is None and far.contains(approx()) is False
    assert near.contains(approx(location_approx=False)) is False  # a precise location is still trusted

    m = match(approx(), Criteria(areas=[near]))
    assert m.ok and m.unverified == ["area"]
    assert not match(approx(), Criteria(areas=[far])).ok

    ring = [[-0.08, 51.54], [-0.07, 51.54], [-0.07, 51.545], [-0.08, 51.545], [-0.08, 51.54]]
    assert Area(polygon=ring).contains(approx()) is None       # centre 100m outside: could be inside
    assert Area(polygon=ring).contains(approx(lat=51.60)) is False
    assert Area(outcodes=["E8"]).contains(approx()) is True     # the district itself is known exactly

    c = Criteria(max_station_m=800)
    assert match(approx(), c, station_m=1500).unverified == ["station"]
    assert not match(approx(), c, station_m=3500).ok
    assert not match(approx(location_approx=False), c, station_m=1500).ok


def test_approximate_commute_gets_slack_and_a_flag():
    work = Destination("Work", 51.5, -0.1, max_minutes=40)
    c = Criteria(commutes=[work])
    assert match(approx(), c, commute_minutes={work.key: 50}).unverified == ["commute"]
    assert not match(approx(), c, commute_minutes={work.key: 60}).ok
    assert match(approx(), c, commute_minutes={work.key: 30}).unverified == ["commute"]
    assert match(approx(location_approx=False), c, commute_minutes={work.key: 30}).unverified == []
    assert not match(approx(location_approx=False), c, commute_minutes={work.key: 50}).ok


def test_distance_to_ring():
    ring = [[-0.08, 51.54], [-0.07, 51.54], [-0.07, 51.545], [-0.08, 51.545]]
    assert distance_to_ring_m(51.546, -0.075, ring) == pytest.approx(111, abs=2)   # 0.001° north of the top edge
    assert distance_to_ring_m(51.5425, -0.068, ring) == pytest.approx(139, abs=3)  # 0.002° east of the right edge
