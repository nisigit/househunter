"""Parsers against synthetic pages that mirror each source's real structure (no scraped content committed)."""

import json
from datetime import date

from househunter.models import Listing, to_pcm
from househunter.sources import outcode_from, rightmove, spareroom


def test_weekly_rent_uses_52_over_12():
    assert to_pcm(300, "pw") == 1300
    assert to_pcm(1500, "pcm") == 1500


def test_outcode_from_address():
    assert outcode_from("Whitton, TW2") == "TW2"
    assert outcode_from("Rope St, London, SE16 7AB") == "SE16"
    assert outcode_from("Shoreditch, EC2A") == "EC2A"
    assert outcode_from("Mare Street, Hackney") is None


# --- Rightmove ---------------------------------------------------------------

def _rm_property(**over):
    p = {
        "id": 111, "bedrooms": 1, "bathrooms": 1, "summary": "Bright flat", "displayAddress": "Dalston, E8",
        "location": {"latitude": 51.546, "longitude": -0.075}, "propertySubType": "Flat",
        "price": {"amount": 1800, "frequency": "monthly"}, "featuredProperty": False,
        "letAvailableDate": "2026-12-01T00:00:00Z", "firstVisibleDate": "2026-11-28T09:00:00Z",
        "propertyImages": {"images": [{"srcUrl": "https://img/1.jpg"}]}, "keyFeatures": [],
        "formattedBranchName": " by Acme Lettings, Hackney", "propertyTypeFullDescription": "1 bedroom flat",
    }
    p.update(over)
    return p


def _rm_page(props, total=2):
    data = {"props": {"pageProps": {"searchResults": {"properties": props, "resultCount": f"{total:,}"}}}}
    return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></html>'


def test_rightmove_search_parses_whole_and_rooms():
    html = _rm_page([
        _rm_property(featuredProperty=True),
        _rm_property(id=222, propertySubType="House Share", price={"amount": 250, "frequency": "weekly"},
                     summary="Double room with en-suite"),
        _rm_property(id=333, propertySubType="Studio", bedrooms=1),
    ], total=1234)
    listings, total = rightmove.parse_search(html)
    assert total == 1234
    flat, room, studio = listings
    assert (flat.kind, flat.price_pcm, flat.outcode, flat.featured) == ("whole", 1800, "E8", True)
    assert flat.agent == "Acme Lettings, Hackney"
    assert flat.available_from == date(2026, 12, 1) and flat.detail_fetched
    assert (room.kind, room.price_pcm, room.ensuite, room.detail_fetched) == ("room", 1083, True, False)
    assert studio.bedrooms == 0


def test_rightmove_room_search_forces_room_kind():
    listings, _ = rightmove.parse_search(_rm_page([_rm_property(propertySubType="Studio")]), rooms=True)
    assert listings[0].kind == "room"


def test_rightmove_skips_unpriced():
    listings, _ = rightmove.parse_search(_rm_page([_rm_property(price={"amount": None, "frequency": "monthly"})]))
    assert listings == []


def _rm_detail(description, features=(), lettings=None):
    # __PAGE_MODEL.data is a JSON string of a flat array; dict values are indexes into it.
    arr = [
        {"propertyData": 1},
        {"text": 2, "keyFeatures": 4, "lettings": 5},
        {"description": 3},
        description,
        [6 + i for i in range(len(features))],
        {"letAvailableDate": 6 + len(features), "deposit": 7 + len(features), "furnishType": 8 + len(features)},
        *features,
        *(lettings or ["Now", 1200, "Furnished"]),
    ]
    model = json.dumps({"data": json.dumps(arr)})
    return f"<script>window.__PAGE_MODEL = {model};</script>"


def _room():
    return Listing(source="rightmove", source_id="1", url="u", kind="room", title="Room",
                   price_amount=1000, price_period="pcm")


def test_rightmove_detail_reads_ensuite_bills_housemates():
    html = _rm_detail("A rare en-suite double room.<br />All bills, internet and council tax included. "
                      "Share the house with four other young professionals.", ["Room Only"])
    lst = rightmove.parse_detail(html, _room())
    assert lst.ensuite is True and lst.bills_included is True and lst.housemates == 4
    assert lst.furnished == "Furnished" and lst.available_from == date.today()
    assert "<br" not in lst.summary


def test_rightmove_detail_no_ensuite_mention_means_false():
    lst = rightmove.parse_detail(_rm_detail("Lovely double room, shared kitchen."), _room())
    assert lst.ensuite is False and lst.bills_included is None and lst.housemates is None


# --- SpareRoom ---------------------------------------------------------------

def _sr_card(id_, headline, normalised, period="pcm", brand="free", rooms="3"):
    return f"""
    <li class="listing-result" data-listing-id="{id_}" data-listing-type="offered" data-listing-brand="{brand}"
        data-listing-title=" Room in Hackney " data-listing-neighbourhood="Hackney" data-listing-postcode="e8"
        data-listing-property-type="flat" data-listing-rooms-in-property="{rooms}"
        data-listing-advertiser-role="live in landlord" data-listing-days-old="0"
        data-listing-ad-headline-rate="{headline}" data-listing-ad-rate-normalised="{normalised}"
        data-listing-ad-headline-rate-period="{period}">
      <article><img src="//photos/1.jpg"></article>
    </li>"""


def test_spareroom_search_cards():
    html = "<ul>" + _sr_card(1, "£950", "£950", brand="featured") + _sr_card(2, "£220", "£220", period="pw") \
        + _sr_card(3, "£3,200", "£1,600", rooms="2") + "</ul>"
    featured, weekly, whole = spareroom.parse_search(html)
    assert featured.featured and featured.kind == "room" and featured.outcode == "E8"
    assert featured.title == "Room in Hackney" and featured.image_url == "https://photos/1.jpg"
    assert featured.total_rooms == 3 and featured.max_sharers == 2
    assert weekly.price_pcm == 953
    assert (whole.kind, whole.price_pcm, whole.bedrooms, whole.total_rooms) == ("whole", 3200, 2, None)


def _sr_detail(rows, facts):
    def dl(pairs):
        return '<dl class="feature-list">' + "".join(
            f'<dt class="feature-list__key">{k}</dt><dd class="feature-list__value">{v}</dd>' for k, v in pairs
        ) + "</dl>"
    return (f"<h1>Double room in Hackney</h1>{dl(rows)}{dl(facts)}"
            '<script>location: {latitude: "51.5461",longitude: "-0.0752",},</script>')


def test_spareroom_detail_rooms_and_household():
    html = _sr_detail(
        [("£900 pcm", "double"), ("£1,050 pcm", "double (En suite)")],
        [("Available", "8th Jan 2027"), ("Bills included?", "Yes"), ("Furnishings", "Furnished"),
         ("#\n   housemates", "2"), ("Total # rooms", "4")],
    )
    card = spareroom.parse_search(_sr_card(9, "£900", "£900"))[0]
    lst = spareroom.parse_detail(html, card)
    assert [(r.price_pcm, r.room_type, r.ensuite) for r in lst.room_options] == [(900, "double", False),
                                                                                  (1050, "double", True)]
    assert lst.price_pcm == 900 and lst.ensuite is True
    assert (lst.housemates, lst.total_rooms, lst.max_sharers) == (2, 4, 3)
    assert lst.bills_included is True and lst.available_from == date(2027, 1, 8)
    assert (lst.lat, lst.lng) == (51.5461, -0.0752) and lst.detail_fetched


def test_spareroom_detail_whole_property_reversed_rows():
    card = spareroom.parse_search(_sr_card(3, "£3,200", "£1,600", rooms="2"))[0]
    lst = spareroom.parse_detail(_sr_detail([("Double room", "£1,600 pcm"), ("Double room", "£1,600 pcm")], []), card)
    assert len(lst.room_options) == 2
    assert lst.price_pcm == 3200  # whole-property rent is kept, not replaced by a per-room price
