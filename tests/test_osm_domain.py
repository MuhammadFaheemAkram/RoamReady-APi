"""
The pure OpenStreetMap part (Phase 7): parsing real elements, categories,
names, collapsing node/way pairs, ranking, ids and the query.
"""

import random

import pytest

from app.domain.osm import (
    RawPlace,
    build_query,
    category_for,
    collapse_duplicates,
    display_name,
    fold,
    most_notable,
    parse_element,
    slugify,
    suggest_place_id,
)
from app.models import PlaceCategory
from tests.osm_support import GARDEN_REF, HOTEL_REF, LISBON_ELEMENTS, PASTRY_REF, TOWER_REF


def parsed_recording() -> dict[str, RawPlace]:
    places = {}
    for element in LISBON_ELEMENTS:
        place, _ = parse_element(element)
        if place is not None:
            places[place.osm_ref] = place
    return places


# ------------------------------------------------------------------ the recording


def test_the_recorded_lisbon_answer():
    places = parsed_recording()
    assert len(places) == 13  # 14 elements, one hotel
    assert HOTEL_REF not in places

    tower = places[TOWER_REF]
    assert tower.name == "Tower of Belém"  # name:en wins over "Torre de Belém"
    assert tower.category == PlaceCategory.LANDMARK
    assert (round(tower.latitude, 4), round(tower.longitude, 4)) == (38.6916, -9.2159)  # the way's centre
    assert tower.tags["name"] == "Torre de Belém"  # every name is kept for the duplicate check

    assert places[PASTRY_REF].category == PlaceCategory.FOOD  # a pastry shop, whatever else it's tagged
    assert places[GARDEN_REF].name == "Vasco da Gama Garden"
    categories = {place.category for place in places.values()}
    assert categories == set(PlaceCategory)  # the recording covers all six


def test_only_the_useful_tags_are_kept():
    element = {
        "type": "node",
        "id": 1,
        "lat": 38.7,
        "lon": -9.1,
        "tags": {"name": "Somewhere", "tourism": "museum", "fixme": "check", "source": "survey", "website": "https://x.pt"},
    }
    place, _ = parse_element(element)
    assert place.tags == {"name": "Somewhere", "tourism": "museum", "website": "https://x.pt"}


@pytest.mark.parametrize(
    "element, reason",
    [
        ("not a dict", "malformed"),
        ({"type": "area", "id": 1, "tags": {"name": "X y"}}, "malformed"),
        ({"type": "node", "id": "12", "lat": 1, "lon": 1, "tags": {"name": "X y"}}, "malformed"),
        ({"type": "node", "id": 12, "lat": 1, "lon": 1}, "malformed"),
        ({"type": "node", "id": 12, "lat": 1, "lon": 1, "tags": {"tourism": "museum"}}, "no_name"),
        ({"type": "way", "id": 12, "tags": {"name": "A park", "leisure": "park"}}, "no_position"),
        ({"type": "node", "id": 12, "lat": 91, "lon": 1, "tags": {"name": "X y", "tourism": "museum"}}, "no_position"),
        ({"type": "node", "id": 12, "lat": float("nan"), "lon": 1, "tags": {"name": "X y", "tourism": "museum"}}, "no_position"),
        ({"type": "node", "id": 12, "lat": 1, "lon": 1, "tags": {"name": "X y", "tourism": "hostel"}}, "not_a_sight"),
        ({"type": "node", "id": 12, "lat": 1, "lon": 1, "tags": {"name": "X y", "amenity": "bench"}}, "not_a_sight"),
    ],
)
def test_what_cant_be_a_place_and_why(element, reason):
    assert parse_element(element) == (None, reason)


# ------------------------------------------------------------------ rules


@pytest.mark.parametrize(
    "tags, category",
    [
        ({"tourism": "museum", "historic": "castle"}, PlaceCategory.MUSEUM),  # a museum in a castle
        ({"tourism": "hotel", "historic": "castle"}, None),  # a hotel in a palace
        ({"tourism": "attraction", "shop": "pastry"}, PlaceCategory.FOOD),
        ({"amenity": "marketplace"}, PlaceCategory.FOOD),
        ({"amenity": "theatre"}, PlaceCategory.CULTURE),
        ({"tourism": "artwork", "historic": "memorial"}, PlaceCategory.CULTURE),
        ({"shop": "mall"}, PlaceCategory.SHOPPING),
        ({"leisure": "park"}, PlaceCategory.NATURE),
        ({"tourism": "zoo"}, PlaceCategory.NATURE),
        ({"historic": "monastery", "amenity": "place_of_worship"}, PlaceCategory.LANDMARK),
        ({"tourism": "viewpoint"}, PlaceCategory.LANDMARK),
        ({"shop": "supermarket"}, None),
    ],
)
def test_categories_first_rule_wins(tags, category):
    assert category_for(tags) == category


def test_names():
    assert display_name({"name": "Torre de Belém", "name:en": "Tower of Belém"}) == "Tower of Belém"
    assert display_name({"name": "東京タワー", "int_name": "Tokyo Tower"}) == "Tokyo Tower"
    assert display_name({"name": "  Jardim   da Estrela "}) == "Jardim da Estrela"
    assert display_name({"name:en": "X", "name": "Long enough"}) == "Long enough"  # too short: next one
    assert display_name({"name": "a" * 121}) is None
    assert fold("Torre de BELÉM ") == "torre de belem"


def place(ref: str, name: str, latitude: float, longitude: float, score: float = 0) -> RawPlace:
    return RawPlace(ref, name, PlaceCategory.MUSEUM, latitude, longitude, {}, score)


def test_a_node_and_its_building_collapse_to_one():
    node = place("node/2", "Museu do Fado", 38.7114, -9.1270, score=1)
    building = place("way/9", "Museu do Fado", 38.7115, -9.1271, score=3)  # ~14 m away, more notable
    elsewhere = place("node/5", "Museu do Fado", 38.7300, -9.1500)  # same name, 3 km: another place
    kept, dropped = collapse_duplicates([node, elsewhere, building])
    assert [item.osm_ref for item in kept] == ["way/9", "node/5"]
    assert dropped == 1


def test_collapsing_does_not_depend_on_the_order():
    places = []
    for index in range(30):
        places.append(place(f"node/{index}", f"Place {index % 7}", 38.70 + (index % 3) * 0.0003, -9.13, score=index % 4))
    expected = [item.osm_ref for item in collapse_duplicates(places)[0]]
    for seed in range(5):
        shuffled = list(places)
        random.Random(seed).shuffle(shuffled)
        assert [item.osm_ref for item in collapse_duplicates(shuffled)[0]] == expected


def test_most_notable_first():
    places = [place("node/1", "Aa", 0, 0, 1), place("node/2", "Bb", 0, 0, 5), place("node/3", "Cc", 0, 0, 5)]
    assert [item.osm_ref for item in most_notable(places, 2)] == ["node/2", "node/3"]


def test_place_ids():
    assert slugify("Tower of Belém") == "tower-of-belem"
    assert slugify("Museu de Arte Contemporânea MAC/CCB") == "museu-de-arte-contemporanea-mac-ccb"
    assert suggest_place_id("Tower of Belém", "lisbon", set()) == "tower-of-belem"
    assert suggest_place_id("Tower of Belém", "lisbon", {"tower-of-belem"}) == "lisbon-tower-of-belem"
    taken = {"tower-of-belem", "lisbon-tower-of-belem", "lisbon-tower-of-belem-2"}
    assert suggest_place_id("Tower of Belém", "lisbon", taken) == "lisbon-tower-of-belem-3"
    assert suggest_place_id("Nearby", "lisbon", set()) == "lisbon-nearby"  # a reserved word
    assert suggest_place_id("東京", "tokyo", set()) == "place"


def test_the_query_asks_for_the_box_south_west_north_east():
    query = build_query(38.68, -9.24, 38.8, -9.08, limit=500, timeout_seconds=90)
    assert query.startswith("[out:json][timeout:90];")
    assert query.count("(38.68,-9.24,38.8,-9.08)") == 5
    assert '["name"]["wikidata"]' in query
    assert query.endswith("out center tags 500;")
