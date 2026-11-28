from househunter.geo import nearest_station, point_in_polygon
from househunter.matching import Criteria, match
from househunter.models import Listing, RoomOption
from househunter.run import Profile, combined_query


def flat(**kw) -> Listing:
    d = dict(source="t", source_id="1", url="u", kind="whole", title="Flat", price_amount=1800,
             price_period="pcm", bedrooms=1, lat=51.546, lng=-0.075, outcode="E8")
    d.update(kw)
    return Listing(**d)


def room(**kw) -> Listing:
    return flat(kind="room", bedrooms=None, **kw)


def test_whole_price_and_bedrooms():
    c = Criteria(kinds=["whole"], max_price_pcm=2000, min_bedrooms=0, max_bedrooms=1)
    assert match(flat(), c).ok
    assert match(flat(bedrooms=0), c).ok
    assert not match(flat(bedrooms=2), c).ok
    assert not match(flat(price_amount=500, price_period="pw"), c).ok  # £2,167 pcm
    assert not match(room(), c).ok


def test_ensuite_and_price_must_hold_for_the_same_room():
    c = Criteria(kinds=["room"], max_price_pcm=1000, ensuite_only=True)
    cheap_shared_dear_ensuite = room(room_options=[RoomOption(900, "pcm", "double", False),
                                                   RoomOption(1100, "pcm", "double", True)])
    assert not match(cheap_shared_dear_ensuite, c).ok
    assert match(room(room_options=[RoomOption(950, "pcm", "double", True)]), c).ok


def test_unknowns_are_flagged_not_rejected():
    c = Criteria(kinds=["room"], ensuite_only=True, max_sharers=3, max_station_m=800)
    m = match(room(), c)
    assert m.ok and set(m.unverified) == {"en-suite", "sharers", "station"}
    assert not match(room(ensuite=False), c).ok


def test_max_sharers_uses_full_occupancy():
    c = Criteria(kinds=["room"], max_sharers=2)
    assert match(room(total_rooms=3, housemates=1), c).ok
    assert not match(room(total_rooms=5, housemates=1), c).ok  # 4 others once every room is let
    assert not match(room(housemates=3), c).ok


def test_areas_any_of():
    dalston = {"center": [-0.0755, 51.5450], "radius_m": 1000}
    c = Criteria.from_dict({"areas": [dalston, {"outcodes": ["SW9"]}]})
    assert match(flat(), c).ok
    assert match(flat(lat=51.47, lng=-0.11, outcode="SW9"), c).ok
    assert not match(flat(lat=51.47, lng=-0.20, outcode="SW6"), c).ok
    m = match(flat(lat=None, lng=None, outcode=None), c)
    assert m.ok and m.unverified == ["area"]


def test_station_distance():
    c = Criteria(max_station_m=500)
    assert match(flat(), c, station_m=420).ok
    assert not match(flat(), c, station_m=650).ok


def test_point_in_polygon_geojson_order():
    square = [[-0.1, 51.5], [-0.05, 51.5], [-0.05, 51.55], [-0.1, 51.55], [-0.1, 51.5]]
    assert point_in_polygon(51.52, -0.07, square)
    assert not point_in_polygon(51.52, -0.12, square)


def test_nearest_station():
    station, metres = nearest_station(51.5133, -0.0890)  # Bank junction
    assert station["name"] == "Bank" and metres < 200
    station, _ = nearest_station(51.5133, -0.0890, frozenset({"elizabeth-line"}))
    assert "elizabeth-line" in station["modes"]


def test_combined_query_is_loosest():
    q = combined_query([
        Profile(1, "rooms", Criteria(kinds=["room"], max_price_pcm=1200)),
        Profile(2, "flats", Criteria(kinds=["whole"], max_price_pcm=2000, min_bedrooms=0, max_bedrooms=1)),
    ])
    assert q.kinds == {"room", "whole"}
    assert (q.max_price_pcm, q.min_bedrooms, q.max_bedrooms) == (2000, 0, 1)  # from the flats profile only
    assert q.room_max_price_pcm == 1200
