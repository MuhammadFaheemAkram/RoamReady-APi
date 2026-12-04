"""
The content files (content/cities/*.yaml) and the checks that guard them
(app/domain/content.py). No database: these are pure functions.
"""

import math
from pathlib import Path

import pytest
import yaml

from app.domain.content import ContentError, load_content
from app.domain.geo import EARTH_RADIUS_M, haversine_m
from tests.conftest import CONTENT_DIR, real_content

# Every id the two apps use today. The merge must keep ALL of them, so that
# places a phone has saved, or put in a trip, still match after the switch.
ANDROID_CITY_IDS = {"lisbon", "kyoto", "cape-town"}
ANDROID_PLACE_IDS = {
    "belem-tower", "gulbenkian", "time-out-market",
    "fushimi-inari", "railway-museum", "nishiki-market",
    "table-mountain", "zeitz-mocaa", "bo-kaap",
}
IOS_CITY_IDS = {"paris", "tokyo", "newyork", "rome", "barcelona"}
IOS_PLACE_IDS = {
    "paris-eiffel", "paris-louvre", "paris-lecomptoir", "paris-luxembourg",
    "tokyo-sensoji", "tokyo-skytree", "tokyo-tsukiji", "tokyo-ueno",
    "newyork-centralpark", "newyork-met", "newyork-statueofliberty", "newyork-chelseamarket",
    "rome-colosseum", "rome-vatican", "rome-trastevere", "rome-trevi",
    "barcelona-sagrada", "barcelona-guell", "barcelona-boqueria", "barcelona-picasso",
}


def all_place_ids() -> set[str]:
    ids = set()
    for city in real_content().cities:
        for place in city.places:
            ids.add(place.id)
    return ids


# ------------------------------------------------------------- the real files


def test_the_real_content_is_valid_and_merged():
    content = real_content()
    assert content.counts() == {"cities": 8, "places": 29}

    city_ids = set()
    for city in content.cities:
        city_ids.add(city.id)
    assert city_ids == ANDROID_CITY_IDS | IOS_CITY_IDS
    assert all_place_ids() == ANDROID_PLACE_IDS | IOS_PLACE_IDS


def test_cities_come_sorted_by_id():
    ids = []
    for city in real_content().cities:
        ids.append(city.id)
    assert ids == sorted(ids)


# ------------------------------------------------------------- haversine


def test_haversine_known_distances():
    # Same point: 0.
    assert haversine_m(38.7223, -9.1393, 38.7223, -9.1393) == 0
    # London -> Paris: about 343.5 km (sphere maths; the real ellipsoid says 343.9).
    london_paris = haversine_m(51.5074, -0.1278, 48.8566, 2.3522)
    assert 342_500 < london_paris < 344_500
    # Opposite sides of the Earth: half its circumference, no math error at a = 1.
    assert haversine_m(0, 0, 0, 180) == pytest.approx(math.pi * EARTH_RADIUS_M)


def test_haversine_is_symmetric():
    there = haversine_m(38.6916, -9.2160, 38.7069, -9.1459)
    back = haversine_m(38.7069, -9.1459, 38.6916, -9.2160)
    assert there == pytest.approx(back)


# ------------------------------------------------------------- the checks


def write_city(directory: Path, city: dict, file_name: str | None = None) -> None:
    cities_dir = directory / "cities"
    cities_dir.mkdir(exist_ok=True)
    name = file_name or f"{city['id']}.yaml"
    (cities_dir / name).write_text(yaml.safe_dump(city, allow_unicode=True, sort_keys=False), encoding="utf-8")


def lisbon_dict() -> dict:
    """Lisbon exactly as in its file (camelCase keys), as a plain dict to break."""
    raw = yaml.safe_load((CONTENT_DIR / "cities" / "lisbon.yaml").read_text(encoding="utf-8"))
    return raw


def problems_for(tmp_path: Path, city: dict, file_name: str | None = None) -> list[str]:
    write_city(tmp_path, city, file_name)
    with pytest.raises(ContentError) as caught:
        load_content(tmp_path)
    return caught.value.problems


def test_a_valid_city_loads(tmp_path):
    write_city(tmp_path, lisbon_dict())
    assert load_content(tmp_path).counts() == {"cities": 1, "places": 3}


def test_swapped_latitude_and_longitude_are_caught(tmp_path):
    city = lisbon_dict()
    place = city["places"][0]
    place["latitude"], place["longitude"] = place["longitude"], place["latitude"]
    problems = problems_for(tmp_path, city)
    assert len(problems) == 1
    assert "belem-tower" in problems[0]
    assert "swapped" in problems[0]


def test_a_lost_minus_sign_is_caught(tmp_path):
    # Cape Town is at -33.9 (south). 33.9 north is in Lebanon.
    raw = yaml.safe_load((CONTENT_DIR / "cities" / "cape-town.yaml").read_text(encoding="utf-8"))
    raw["places"][0]["latitude"] = abs(raw["places"][0]["latitude"])
    problems = problems_for(tmp_path, raw)
    assert "table-mountain" in problems[0]


def test_copied_coordinates_are_caught(tmp_path):
    city = lisbon_dict()
    city["places"][1]["latitude"] = city["places"][0]["latitude"]
    city["places"][1]["longitude"] = city["places"][0]["longitude"]
    problems = problems_for(tmp_path, city)
    assert "copied coordinates" in problems[0]


def test_coordinates_out_of_range_are_refused(tmp_path):
    city = lisbon_dict()
    city["latitude"] = 91
    problems = problems_for(tmp_path, city)
    assert any("latitude" in problem for problem in problems)


def test_the_file_name_must_be_the_id(tmp_path):
    problems = problems_for(tmp_path, lisbon_dict(), file_name="lisboa.yaml")
    assert "lisboa.yaml" in problems[0]


def test_place_ids_are_unique_across_files(tmp_path):
    write_city(tmp_path, lisbon_dict())
    copy = lisbon_dict()
    copy["id"] = "lisbon-two"
    problems = problems_for(tmp_path, copy)
    assert len(problems) == 3  # one per place
    # (Files are read in name order: "lisbon-two" sorts before "lisbon.yaml".)
    assert "'belem-tower' is used in both lisbon-two.yaml and lisbon.yaml" in problems[0]


@pytest.mark.parametrize(
    "change, expected",
    [
        ({"timeZone": "Europe/Lisboa"}, "unknown time zone"),
        ({"imageUrl": "http://images.example.com/x.jpg"}, "imageUrl"),
        ({"travelTip": ["a typo in the key"]}, "travelTip"),  # extra="forbid"
        ({"id": "Lisbon"}, "id"),  # not a slug
        ({"travelTips": []}, "travelTips"),
        ({"places": []}, "places"),
    ],
)
def test_bad_fields_are_refused(tmp_path, change, expected):
    city = lisbon_dict()
    city.update(change)
    problems = problems_for(tmp_path, city)
    assert any(expected in problem for problem in problems), problems


def test_bad_place_fields_are_refused(tmp_path):
    city = lisbon_dict()
    city["places"][0]["rating"] = 5.5
    city["places"][1]["category"] = "BEACH"
    problems = problems_for(tmp_path, city)
    assert len(problems) == 2


def test_not_yaml_and_no_files(tmp_path):
    with pytest.raises(ContentError):
        load_content(tmp_path)  # no cities/ at all
    (tmp_path / "cities").mkdir()
    (tmp_path / "cities" / "broken.yaml").write_text("id: [unclosed", encoding="utf-8")
    with pytest.raises(ContentError) as caught:
        load_content(tmp_path)
    assert "not valid YAML" in caught.value.problems[0]


# ------------------------------------------------------------- the content hash


def test_hash_ignores_formatting_and_place_order(tmp_path):
    original = real_content().cities[0]
    city = yaml.safe_load((CONTENT_DIR / "cities" / f"{original.id}.yaml").read_text(encoding="utf-8"))
    city["places"].reverse()
    # A different layout and a comment: still the same content.
    text = "# a comment\n" + yaml.safe_dump(city, allow_unicode=True, sort_keys=True, indent=4)
    (tmp_path / "cities").mkdir()
    (tmp_path / "cities" / f"{original.id}.yaml").write_text(text, encoding="utf-8")
    assert load_content(tmp_path).cities[0].content_hash() == original.content_hash()


def test_hash_changes_with_the_content():
    city = real_content().cities[0]
    renamed = city.model_copy(update={"name": city.name + "!"})
    assert renamed.content_hash() != city.content_hash()

    moved_place = city.places[0].model_copy(update={"latitude": city.places[0].latitude + 0.0001})
    moved = city.model_copy(update={"places": [moved_place] + list(city.places[1:])})
    assert moved.content_hash() != city.content_hash()


# ------------------------------------------------------------- Phase 2: bounds


def test_every_real_city_has_its_places_and_centre_inside_its_bounds():
    for city in real_content().cities:
        assert city.bounds.contains(city.latitude, city.longitude), city.id
        for place in city.places:
            assert city.bounds.contains(place.latitude, place.longitude), place.id


def test_no_two_real_city_boxes_overlap():
    # Overlap is allowed (the nearer centre wins), but the catalog has none
    # today: an overlap between these far-apart cities would be a typo.
    cities = real_content().cities
    for first_index in range(len(cities)):
        for second_index in range(first_index + 1, len(cities)):
            a = cities[first_index].bounds
            b = cities[second_index].bounds
            overlap = a.south < b.north and b.south < a.north and a.west < b.east and b.west < a.east
            assert not overlap, (cities[first_index].id, cities[second_index].id)


def test_bounds_edges_must_be_in_order(tmp_path):
    city = lisbon_dict()
    city["bounds"]["south"], city["bounds"]["north"] = city["bounds"]["north"], city["bounds"]["south"]
    problems = problems_for(tmp_path, city)
    # One problem, not also "every place is outside" (that follows from it).
    assert problems == ["lisbon.yaml: bounds must have south < north and west < east"]


def test_the_centre_must_be_inside_the_bounds(tmp_path):
    city = lisbon_dict()
    city["bounds"]["north"] = 38.70  # Lisbon's centre is at 38.7223
    problems = problems_for(tmp_path, city)
    assert "the city's centre is outside its bounds" in problems[0]


def test_every_place_must_be_inside_the_bounds(tmp_path):
    city = lisbon_dict()
    city["bounds"]["west"] = -9.20  # Belém Tower is at -9.216
    problems = problems_for(tmp_path, city)
    assert problems == ["lisbon.yaml: place 'belem-tower' is outside Lisbon's bounds"]


def test_bounds_are_required(tmp_path):
    city = lisbon_dict()
    del city["bounds"]
    problems = problems_for(tmp_path, city)
    assert problems == ["lisbon.yaml: bounds: Field required"]


@pytest.mark.parametrize("word", ["locate", "nearby", "search"])
def test_api_path_words_cannot_be_ids(tmp_path, word):
    # GET /cities/locate would never reach a city called "locate".
    city = lisbon_dict()
    city["id"] = word
    city["places"][0]["id"] = word
    problems = problems_for(tmp_path, city, file_name=f"{word}.yaml")
    assert len(problems) == 2
    assert "reserved word" in problems[0]
    assert "reserved word" in problems[1]
