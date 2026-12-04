"""
The public catalog endpoints: what they return, in which order, the HTTP
caching (ETag / 304 / Cache-Control), and how many queries each costs.
"""

from tests.conftest import API, import_catalog, real_content
from tests.test_catalog_import import drop_place, rename_place, without_city

# The keys the apps' DTOs read today (Android CityDto / PlaceDto, iOS CityDTO / PlaceDTO).
APP_CITY_KEYS = {"id", "name", "country", "description", "imageUrl", "travelTips"}
APP_PLACE_KEYS = {"id", "cityId", "name", "description", "category", "imageUrl", "rating"}


def ids_of(items: list[dict]) -> list[str]:
    ids = []
    for item in items:
        ids.append(item["id"])
    return ids


# ---------------------------------------------------------------- GET /cities


async def test_cities_a_to_z_with_the_new_fields(client, imported):
    response = await client.get(f"{API}/cities")
    assert response.status_code == 200
    cities = response.json()
    assert ids_of(cities) == ["barcelona", "cape-town", "kyoto", "lisbon", "newyork", "paris", "rome", "tokyo"]

    lisbon = cities[3]
    assert APP_CITY_KEYS <= set(lisbon)
    assert lisbon["latitude"] == 38.7223
    assert lisbon["longitude"] == -9.1393
    assert lisbon["timeZone"] == "Europe/Lisbon"
    assert lisbon["placeCount"] == 3
    assert lisbon["version"] == 1
    assert lisbon["updatedAt"].endswith("Z")
    assert lisbon["travelTips"][0] == "Wear shoes with good grip"


async def test_cities_need_no_login_and_are_publicly_cacheable(client, imported):
    response = await client.get(f"{API}/cities")
    assert response.headers["etag"] == '"cities-v1-f1"'
    assert response.headers["cache-control"] == "public, max-age=300"


async def test_personal_answers_are_never_cacheable(user_client):
    # The opposite rule, set once in the middleware for /me, /settings and /auth.
    assert (await user_client.get(f"{API}/me")).headers["cache-control"] == "private, no-store"
    assert (await user_client.get(f"{API}/settings")).headers["cache-control"] == "private, no-store"


async def test_a_fresh_server_has_an_empty_but_cacheable_list(client):
    response = await client.get(f"{API}/cities")
    assert response.status_code == 200
    assert response.json() == []
    assert response.headers["etag"] == '"cities-v0-f1"'


async def test_retired_cities_leave_the_list(client, imported):
    await import_catalog(without_city(real_content(), "kyoto"))
    response = await client.get(f"{API}/cities")
    assert "kyoto" not in ids_of(response.json())
    assert response.headers["etag"] == '"cities-v2-f1"'


# ---------------------------------------------------------------- 304s


async def test_if_none_match_gives_a_304_without_a_body(client, imported):
    first = await client.get(f"{API}/cities")
    again = await client.get(f"{API}/cities", headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304
    assert again.content == b""
    # A 304 repeats the validators (RFC 9110), so the client can keep caching.
    assert again.headers["etag"] == first.headers["etag"]
    assert again.headers["cache-control"] == "public, max-age=300"


async def test_weak_star_and_lists_of_tags_match(client, imported):
    for header in ('W/"cities-v1-f1"', "*", '"something-else", "cities-v1-f1"'):
        response = await client.get(f"{API}/cities", headers={"If-None-Match": header})
        assert response.status_code == 304, header


async def test_an_old_tag_gets_the_new_list(client, imported):
    await import_catalog(rename_place(real_content(), "rome", "rome-trevi", "Fontana di Trevi"))
    response = await client.get(f"{API}/cities", headers={"If-None-Match": '"cities-v1-f1"'})
    assert response.status_code == 200
    assert response.headers["etag"] == '"cities-v2-f1"'


async def test_an_edit_in_rome_doesnt_invalidate_lisbon(client, imported):
    """The point of per-city versions: phones re-download only what changed."""
    lisbon = await client.get(f"{API}/cities/lisbon/places")
    rome = await client.get(f"{API}/cities/rome/places")

    await import_catalog(rename_place(real_content(), "rome", "rome-trevi", "Fontana di Trevi"))

    lisbon_again = await client.get(f"{API}/cities/lisbon/places", headers={"If-None-Match": lisbon.headers["etag"]})
    rome_again = await client.get(f"{API}/cities/rome/places", headers={"If-None-Match": rome.headers["etag"]})
    assert lisbon_again.status_code == 304
    assert rome_again.status_code == 200
    assert "Fontana di Trevi" in ids_and_names(rome_again.json())


def ids_and_names(places: list[dict]) -> list[str]:
    names = []
    for place in places:
        names.append(place["name"])
    return names


# ---------------------------------------------------------------- GET /cities/{id}


async def test_one_city(client, imported):
    response = await client.get(f"{API}/cities/cape-town")
    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "Cape Town"
    assert body["latitude"] == -33.9249  # south: negative
    assert body["timeZone"] == "Africa/Johannesburg"
    assert response.headers["etag"] == '"city-cape-town-v1-f1"'

    again = await client.get(f"{API}/cities/cape-town", headers={"If-None-Match": '"city-cape-town-v1-f1"'})
    assert again.status_code == 304


async def test_unknown_and_retired_cities_are_404_even_with_a_tag(client, imported):
    unknown = await client.get(f"{API}/cities/atlantis")
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "NOT_FOUND"

    await import_catalog(without_city(real_content(), "kyoto"))
    # 404 BEFORE 304: a phone holding Kyoto's old tag must learn Kyoto is gone.
    for path in ("/cities/kyoto", "/cities/kyoto/places"):
        response = await client.get(f"{API}{path}", headers={"If-None-Match": "*"})
        assert response.status_code == 404, path


# ---------------------------------------------------------------- places


async def test_places_best_rated_first(client, imported):
    response = await client.get(f"{API}/cities/lisbon/places")
    assert response.status_code == 200
    places = response.json()
    # Gulbenkian 4.7, Belém Tower 4.6, Time Out Market 4.4.
    assert ids_of(places) == ["gulbenkian", "belem-tower", "time-out-market"]

    belem = places[1]
    assert APP_PLACE_KEYS <= set(belem)
    assert belem["category"] == "LANDMARK"
    assert belem["cityId"] == "lisbon"
    assert (belem["latitude"], belem["longitude"]) == (38.6916, -9.216)
    assert response.headers["etag"] == '"places-lisbon-all-v1-f1"'


async def test_equal_ratings_are_ordered_by_name(client, imported):
    # Rome: Colosseum 4.8; then Trevi Fountain and Vatican Museums both 4.7 (A to Z); then 4.6.
    places = (await client.get(f"{API}/cities/rome/places")).json()
    assert ids_of(places) == ["rome-colosseum", "rome-trevi", "rome-vatican", "rome-trastevere"]


async def test_category_filter_has_its_own_tag(client, imported):
    response = await client.get(f"{API}/cities/lisbon/places", params={"category": "FOOD"})
    assert ids_of(response.json()) == ["time-out-market"]
    assert response.headers["etag"] == '"places-lisbon-food-v1-f1"'

    # The "all" tag doesn't validate the filtered list, and vice versa.
    mismatch = await client.get(
        f"{API}/cities/lisbon/places", params={"category": "FOOD"}, headers={"If-None-Match": '"places-lisbon-all-v1-f1"'}
    )
    assert mismatch.status_code == 200

    empty = await client.get(f"{API}/cities/lisbon/places", params={"category": "SHOPPING"})
    assert empty.status_code == 200
    assert empty.json() == []


async def test_bad_category_and_unknown_city(client, imported):
    lower_case = await client.get(f"{API}/cities/lisbon/places", params={"category": "food"})
    assert lower_case.status_code == 422
    assert (await client.get(f"{API}/cities/atlantis/places")).status_code == 404


async def test_retired_places_leave_the_list(client, imported):
    await import_catalog(drop_place(real_content(), "paris", "paris-lecomptoir"))
    places = (await client.get(f"{API}/cities/paris/places")).json()
    assert "paris-lecomptoir" not in ids_of(places)
    assert (await client.get(f"{API}/cities/paris")).json()["placeCount"] == 3
    assert (await client.get(f"{API}/places/paris-lecomptoir")).status_code == 404


async def test_one_place(client, imported):
    response = await client.get(f"{API}/places/table-mountain")
    assert response.status_code == 200
    assert response.json()["name"] == "Table Mountain"
    assert response.json()["rating"] == 4.9
    assert response.headers["etag"] == '"place-table-mountain-v1-f1"'
    again = await client.get(f"{API}/places/table-mountain", headers={"If-None-Match": response.headers["etag"]})
    assert again.status_code == 304
    assert (await client.get(f"{API}/places/nowhere")).status_code == 404


# ---------------------------------------------------------------- query counts


async def test_query_counts(client, imported, query_counter):
    """
    The 304 path is ONE small query and never builds the answer. (Plus the
    session's own statements: asyncpg sends none extra, so the count is exact.)
    """
    checks = [
        ("/cities", None, 2),
        ("/cities", '"cities-v1-f1"', 1),
        ("/cities/lisbon", None, 1),
        ("/cities/lisbon/places", None, 2),
        ("/cities/lisbon/places", '"places-lisbon-all-v1-f1"', 1),
        ("/places/belem-tower", None, 1),
    ]
    for path, tag, expected in checks:
        headers = {}
        if tag is not None:
            headers["If-None-Match"] = tag
        query_counter.count = 0
        response = await client.get(f"{API}{path}", headers=headers)
        assert response.status_code in (200, 304)
        assert query_counter.count == expected, (path, tag, query_counter.statements)
