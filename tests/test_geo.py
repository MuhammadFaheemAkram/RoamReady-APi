"""
Phase 2's WHERE endpoints: GET /places/nearby and GET /cities/locate.

Reference points used below (Lisbon):
    Rossio square      38.7139, -9.1394   (the centre of the old town)
      -> Time Out Market   ~961 m
      -> Gulbenkian Museum ~2.9 km
      -> Belém Tower       ~6.9 km
    Cascais            38.6979, -9.4215   (a seaside town 24 km west: outside Lisbon's box)
"""

import pytest

from app.core.config import settings
from app.domain.geo import haversine_m
from tests.conftest import API, import_catalog, real_content
from app.domain.content import Content
from tests.test_catalog_import import drop_place, find_city, without_city

ROSSIO = {"lat": 38.7139, "lng": -9.1394}
CASCAIS = {"lat": 38.6979, "lng": -9.4215}
MID_ATLANTIC = {"lat": 30.0, "lng": -40.0}


def ids_of(items: list[dict]) -> list[str]:
    ids = []
    for item in items:
        ids.append(item["id"])
    return ids


# ------------------------------------------------------------ /places/nearby


async def test_nearby_nearest_first_with_distance_and_city(client, imported):
    response = await client.get(f"{API}/places/nearby", params={**ROSSIO, "radiusM": 3000})
    assert response.status_code == 200
    places = response.json()
    assert ids_of(places) == ["time-out-market", "gulbenkian"]

    market = places[0]
    assert market["cityName"] == "Lisbon"
    assert market["category"] == "FOOD"
    # PostGIS measures on the real (flattened) Earth, haversine on a sphere:
    # they agree within half a percent.
    expected = haversine_m(ROSSIO["lat"], ROSSIO["lng"], market["latitude"], market["longitude"])
    assert abs(market["distanceM"] - expected) <= expected * 0.005 + 1
    assert isinstance(market["distanceM"], int)


async def test_nearby_default_radius_is_2_km(client, imported):
    response = await client.get(f"{API}/places/nearby", params=ROSSIO)
    assert ids_of(response.json()) == ["time-out-market"]


async def test_nearby_by_category_and_limit(client, imported):
    museums = await client.get(f"{API}/places/nearby", params={**ROSSIO, "radiusM": 10_000, "category": "MUSEUM"})
    assert ids_of(museums.json()) == ["gulbenkian"]

    first_two = await client.get(f"{API}/places/nearby", params={**ROSSIO, "radiusM": 10_000, "limit": 2})
    assert ids_of(first_two.json()) == ["time-out-market", "gulbenkian"]


async def test_nearby_in_the_middle_of_the_ocean_is_an_empty_list(client, imported):
    response = await client.get(f"{API}/places/nearby", params={**MID_ATLANTIC, "radiusM": 50_000})
    assert response.status_code == 200
    assert response.json() == []


async def test_nearby_leaves_out_retired_places(client, imported):
    await import_catalog(drop_place(real_content(), "lisbon", "time-out-market"))
    response = await client.get(f"{API}/places/nearby", params={**ROSSIO, "radiusM": 3000})
    assert ids_of(response.json()) == ["gulbenkian"]


@pytest.mark.parametrize(
    "params",
    [
        {"lat": 95, "lng": 0},  # latitude only goes to 90
        {"lat": 0, "lng": 181},
        {"lat": 38.7},  # lng missing
        {**ROSSIO, "radiusM": 0},
        {**ROSSIO, "radiusM": 50_001},  # more than 50 km: use the city's place list instead
        {**ROSSIO, "limit": 51},
        {**ROSSIO, "category": "BEACH"},
        {"lat": "nan", "lng": 0},  # not a number is not a coordinate
    ],
)
async def test_nearby_refuses_bad_input(client, imported, params):
    response = await client.get(f"{API}/places/nearby", params=params)
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"


async def test_geo_answers_are_private_and_short_lived(client, imported):
    # They depend on WHERE you are: never shared by a CDN, no ETag.
    for path in ("/places/nearby", "/cities/locate"):
        response = await client.get(f"{API}{path}", params=ROSSIO)
        assert response.headers["cache-control"] == "private, max-age=60"
        assert "etag" not in response.headers


async def test_nearby_is_one_query_after_the_rate_limit(client, imported, query_counter):
    await client.get(f"{API}/places/nearby", params=ROSSIO)  # warm up
    query_counter.count = 0
    query_counter.statements.clear()
    await client.get(f"{API}/places/nearby", params=ROSSIO)
    selects = []
    for statement in query_counter.statements:
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement)
    assert len(selects) == 1
    assert "ST_DWithin" in selects[0]


# ------------------------------------------------------------ /cities/locate


@pytest.mark.parametrize("city", real_content().cities, ids=lambda city: city.id)
async def test_every_city_centre_is_inside_its_city(client, imported, city):
    response = await client.get(f"{API}/cities/locate", params={"lat": city.latitude, "lng": city.longitude})
    body = response.json()
    assert body["match"] == "INSIDE"
    assert body["city"]["id"] == city.id
    assert body["distanceM"] == 0


async def test_locate_inside_a_city(client, imported):
    response = await client.get(f"{API}/cities/locate", params=ROSSIO)
    assert response.status_code == 200
    body = response.json()
    assert body["match"] == "INSIDE"
    assert body["city"]["id"] == "lisbon"
    assert body["city"]["placeCount"] == 3  # the full city card, ready for the app's header
    assert 900 < body["distanceM"] < 1000


async def test_locate_near_a_city(client, imported):
    body = (await client.get(f"{API}/cities/locate", params=CASCAIS)).json()
    assert body["match"] == "NEARBY"
    assert body["city"]["id"] == "lisbon"
    assert 23_000 < body["distanceM"] < 26_000


async def test_locate_nowhere(client, imported):
    response = await client.get(f"{API}/cities/locate", params=MID_ATLANTIC)
    assert response.status_code == 200
    assert response.json() == {"match": "NONE", "city": None, "distanceM": None}


async def test_locate_ignores_retired_cities(client, imported):
    await import_catalog(without_city(real_content(), "lisbon"))
    body = (await client.get(f"{API}/cities/locate", params=ROSSIO)).json()
    assert body["match"] == "NONE"


def with_loures(south: float):
    """
    The real catalog plus a made-up city, Loures, just NORTH of Lisbon: its
    centre is 5.6 km from POINT, Lisbon's is 7.6 km. `south` is where its box
    starts: 38.81 = no overlap with Lisbon's box (which ends at 38.80), 38.75 =
    the two boxes overlap and POINT is in both.
    """
    content = real_content()
    lisbon = find_city(content, "lisbon")
    bounds = lisbon.bounds.model_copy(update={"south": south, "north": 38.95})
    # model_copy skips validation: fine for a test city with no places.
    loures = lisbon.model_copy(
        update={"id": "loures", "name": "Loures", "latitude": 38.83, "longitude": -9.17, "bounds": bounds, "places": []}
    )
    return Content(cities=list(content.cities) + [loures])


POINT = {"lat": 38.79, "lng": -9.13}  # north Lisbon, inside Lisbon's box


async def test_inside_a_box_beats_a_nearer_centre(client):
    await import_catalog(with_loures(south=38.81))
    body = (await client.get(f"{API}/cities/locate", params=POINT)).json()
    assert body["match"] == "INSIDE"
    assert body["city"]["id"] == "lisbon"  # even though Loures' centre is nearer


async def test_overlapping_boxes_go_to_the_nearer_centre(client):
    await import_catalog(with_loures(south=38.75))
    body = (await client.get(f"{API}/cities/locate", params=POINT)).json()
    assert body["match"] == "INSIDE"
    assert body["city"]["id"] == "loures"


# --------------------------------------------------------- routes and limits


async def test_the_words_locate_and_nearby_are_not_ids(client, imported):
    # The geo router is included BEFORE the catalog's, so these never reach
    # /cities/{city_id} or /places/{place_id} (where they'd be a 404).
    assert (await client.get(f"{API}/cities/locate", params=ROSSIO)).status_code == 200
    assert (await client.get(f"{API}/places/nearby", params=ROSSIO)).status_code == 200
    # Without lat/lng it's a 422 from the geo route, not "City not found".
    missing = await client.get(f"{API}/cities/locate")
    assert missing.status_code == 422
    # And the catalog routes still work.
    assert (await client.get(f"{API}/cities/lisbon")).status_code == 200
    assert (await client.get(f"{API}/places/belem-tower")).status_code == 200


async def test_nearby_locate_and_search_share_one_rate_limit(client, imported, monkeypatch):
    monkeypatch.setattr(settings, "geo_limit_per_ip_per_minute", 3)
    assert (await client.get(f"{API}/places/nearby", params=ROSSIO)).status_code == 200
    assert (await client.get(f"{API}/cities/locate", params=ROSSIO)).status_code == 200
    assert (await client.get(f"{API}/search", params={"q": "tower"})).status_code == 200

    response = await client.get(f"{API}/places/nearby", params=ROSSIO)
    assert response.status_code == 429
    assert response.json()["code"] == "RATE_LIMITED"
    assert response.headers["retry-after"] == "31"  # the frozen clock is at :30

    # The plain catalog has no such limit (it's cacheable and cheap).
    assert (await client.get(f"{API}/cities")).status_code == 200
