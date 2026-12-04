"""
GET /search: trigram matching (typos), accent folding, cities by country,
the near-me bonus, and input checks.
"""

import pytest
from sqlalchemy import text

from app.services.search_service import SearchService
from tests.conftest import API, TestSessionLocal, import_catalog, real_content
from tests.test_catalog_import import drop_place

LISBON_ROSSIO = {"lat": 38.7139, "lng": -9.1394}


def ids_of(items: list[dict]) -> list[str]:
    ids = []
    for item in items:
        ids.append(item["id"])
    return ids


async def search(client, **params) -> dict:
    response = await client.get(f"{API}/search", params=params)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(
    ("query", "place_id"),
    [
        ("colloseum", "rome-colosseum"),  # a doubled letter
        ("eifel", "paris-eiffel"),  # a missing one
        ("picaso", "barcelona-picasso"),
        ("sensoji", "tokyo-sensoji"),  # "Senso-ji": the hyphen doesn't matter
        ("belem", "belem-tower"),  # no accent typed: still Belém
        ("GÜELL", "barcelona-guell"),  # capitals and an accent typed
        ("skytree", "tokyo-skytree"),
        ("liberty", "newyork-statueofliberty"),  # one word of a longer name
    ],
)
async def test_typos_accents_and_capitals_still_match(client, imported, query, place_id):
    body = await search(client, q=query)
    assert body["places"][0]["id"] == place_id


async def test_unrelated_names_stay_out(client, imported):
    # "park" alone would match Park Güell; "central park" must not (0.38 < 0.5).
    body = await search(client, q="central park")
    assert ids_of(body["places"]) == ["newyork-centralpark"]


async def test_nothing_matches_gibberish(client, imported):
    assert await search(client, q="xqzwv") == {"query": "xqzwv", "cities": [], "places": []}


async def test_cities_match_by_name_and_by_country(client, imported):
    assert ids_of((await search(client, q="lisbn"))["cities"]) == ["lisbon"]

    japan = await search(client, q="japan")
    assert ids_of(japan["cities"]) == ["kyoto", "tokyo"]  # same score: A to Z
    assert japan["cities"][0]["score"] == 1.0
    assert japan["cities"][0]["placeCount"] == 3
    assert japan["places"] == []


async def test_places_carry_their_city_and_a_score(client, imported):
    place = (await search(client, q="belem tower"))["places"][0]
    assert place["cityName"] == "Lisbon"
    assert place["score"] == 1.0
    assert place["distanceM"] is None  # no lat/lng sent


async def test_without_a_location_equal_scores_go_a_to_z(client, imported):
    body = await search(client, q="museum")
    names = []
    for place in body["places"][:4]:
        names.append(place["name"])
    assert names == ["Gulbenkian Museum", "Kyoto Railway Museum", "Louvre Museum", "Picasso Museum"]


async def test_near_me_comes_first(client, imported):
    # From Barcelona, its Picasso Museum beats the alphabet...
    from_barcelona = await search(client, q="museum", lat=41.3874, lng=2.1686)
    first = from_barcelona["places"][0]
    assert first["id"] == "barcelona-picasso"
    assert 1_000 < first["distanceM"] < 1_500
    assert first["score"] > 1.0  # 1.0 for the name + the near-me bonus

    # ...and from Lisbon, the Gulbenkian does.
    from_lisbon = await search(client, q="museum", **LISBON_ROSSIO)
    assert from_lisbon["places"][0]["id"] == "gulbenkian"
    for place in from_lisbon["places"]:
        assert isinstance(place["distanceM"], int)


async def test_a_better_match_far_away_beats_a_poor_one_nearby(client, imported):
    # "trevi" is an exact word of Rome's Trevi Fountain; nothing in Lisbon is
    # close to it, so the near-me bonus (at most 0.25) can't pull anything up.
    body = await search(client, q="trevi", **LISBON_ROSSIO)
    assert body["places"][0]["id"] == "rome-trevi"


async def test_the_query_is_trimmed_and_spaces_collapsed(client, imported):
    body = await search(client, q="   eiffel    tower  ")
    assert body["query"] == "eiffel tower"
    assert body["places"][0]["id"] == "paris-eiffel"


async def test_limit_applies_to_each_group(client, imported):
    body = await search(client, q="museum", limit=2)
    assert len(body["places"]) == 2


async def test_retired_places_are_not_found(client, imported):
    await import_catalog(drop_place(real_content(), "rome", "rome-colosseum"))
    body = await search(client, q="colosseum")
    assert body["places"] == []


async def test_sql_looking_input_is_just_text(client, imported):
    # Bound parameters: the query is DATA, never part of the SQL.
    body = await search(client, q="%' OR 1=1 --")
    assert body["places"] == []


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({}, "q"),
        ({"q": "a"}, "q"),  # one letter: too short to mean anything
        ({"q": "   a   "}, "q"),  # still one letter after trimming
        ({"q": "x" * 101}, "q"),
        ({"q": "rome", "lat": 41.9}, "lat"),  # lat without lng
        ({"q": "rome", "lng": 12.5}, "lat"),
        ({"q": "rome", "limit": 31}, "limit"),
    ],
)
async def test_search_refuses_bad_input(client, imported, params, field):
    response = await client.get(f"{API}/search", params=params)
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "VALIDATION_ERROR"
    assert body["errors"][0]["field"] == field


async def test_a_nul_character_is_a_422_not_a_500(client, imported):
    # PostgreSQL can't store or compare text with a 0x00 byte.
    response = await client.get(f"{API}/search", params={"q": "rome\x00"})
    assert response.status_code == 422


async def test_search_is_private_and_short_lived(client, imported):
    response = await client.get(f"{API}/search", params={"q": "rome"})
    assert response.headers["cache-control"] == "private, max-age=60"


async def test_the_threshold_never_leaks_to_other_requests(imported):
    # set_config(..., true) lasts until the end of the TRANSACTION. The pooled
    # connection then goes back to the default (0.6) for whoever uses it next.
    async with TestSessionLocal() as session:
        await SearchService(session).search("rome", None, None, 10)
        inside = await session.scalar(text("SELECT current_setting('pg_trgm.word_similarity_threshold')"))
        assert inside == "0.5"
        await session.commit()
        after = await session.scalar(text("SELECT current_setting('pg_trgm.word_similarity_threshold')"))
        assert after == "0.6"
