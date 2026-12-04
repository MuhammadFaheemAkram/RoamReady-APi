"""
CONTENT AS CODE: reading and checking the catalog's YAML files.

    content/cities/
      lisbon.yaml        one file per city: the city, then its places
      kyoto.yaml
      ...

This module is PURE: files in, checked Python objects out. No database, no
HTTP. scripts/import_content.py takes the result and writes it to the
database (app/services/catalog_import.py).

WHY FILES IN GIT, NOT ONLY A DATABASE? (the same reasons as DevJourney)
  - review: a content change is a pull request ("Belém Tower closes Mondays");
  - history: `git log content/` shows who changed what, and when;
  - one source for every environment: dev, test and production load the
    same files, so they never drift apart;
  - tests: tests/test_content.py checks every file on every test run.
Phase 6 adds editing through an admin API on top of this.

WHAT IS CHECKED (errors name the file, so an editor can fix them)
  - the shape: unknown keys, missing keys and wrong types are refused
    (extra="forbid" catches typos like `travelTip:` for `travelTips:`);
  - ids: lower-case slugs; a city's id is its FILE NAME; place ids unique
    across ALL files (a place id is global: trips point at it);
  - texts: not blank, sensible lengths; links https:// only (Android's
    cleartext policy and iOS's ATS would block http anyway);
  - the time zone is a real IANA name;
  - GEOGRAPHY, the new part:
      * latitude -90..90, longitude -180..180;
      * every place is within 50 km of its city's centre. This one check
        catches the classic mistakes: latitude and longitude swapped,
        a minus sign lost (Cape Town is at -33.9, not 33.9, which is in
        Lebanon), or a place filed under the wrong city;
      * two places of one city are not at the SAME spot (< 5 m apart),
        which is almost always a copy-paste of coordinates;
      * (Phase 2) the city's BOUNDS box: south < north, west < east, the
        centre inside it, and every place of the city inside it. The box is
        what "which city am I in?" checks (app/services/geo_service.py).
"""

import json
import hashlib
from pathlib import Path
from typing import Annotated
from zoneinfo import available_timezones

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator
from pydantic.alias_generators import to_camel

from app.domain.geo import haversine_m
from app.models.enums import PlaceCategory, PlaceSource

# A slug: lower-case letters and digits, words joined by single hyphens.
# "cape-town", "paris-eiffel" yes; "Cape_Town", "a--b", "-a" no.
SLUG_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*$"

CitySlug = Annotated[str, StringConstraints(pattern=SLUG_PATTERN, min_length=2, max_length=60)]
PlaceSlug = Annotated[str, StringConstraints(pattern=SLUG_PATTERN, min_length=2, max_length=80)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=10, max_length=600)]
Tip = Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=200)]
# Printable ASCII after https:// (Phase 8). It was `\S+`, but "not
# whitespace" isn't the same set in Python and in the JSON Schema (ECMA)
# regex the apps and Schemathesis use: U+0085 is whitespace to Python only,
# so a generated URL the schema allowed was refused. A real URL is ASCII
# anyway (anything else is percent-encoded: caf%C3%A9.jpg).
HTTPS_URL_PATTERN = r"^https://[!-~]+$"
HttpsUrl = Annotated[str, StringConstraints(strip_whitespace=True, pattern=HTTPS_URL_PATTERN, max_length=500)]

# The geography checks (see the module docstring).
MAX_PLACE_DISTANCE_FROM_CITY_M = 50_000
MIN_DISTANCE_BETWEEN_PLACES_M = 5

KNOWN_TIME_ZONES = available_timezones()

# Words used in API paths next to ids (Phase 2): GET /cities/locate, GET /places/nearby.
RESERVED_IDS = {"locate", "nearby", "search"}

# Phase 7: an OpenStreetMap element: "node/398922337", "way/24341353".
OSM_REF_PATTERN = r"^(node|way|relation)/[0-9]+$"
OsmRef = Annotated[str, StringConstraints(pattern=OSM_REF_PATTERN, max_length=40)]


class ContentError(Exception):
    """The content files are invalid. `problems` lists every problem found (not just the first)."""

    def __init__(self, problems: list[str]):
        super().__init__(f"{len(problems)} content problem(s):\n  - " + "\n  - ".join(problems))
        self.problems = problems


class ContentModel(BaseModel):
    """camelCase keys in the files (imageUrl, travelTips), like the API; unknown keys refused."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid", frozen=True)


class PlaceContent(ContentModel):
    id: PlaceSlug
    name: Name
    description: Description
    category: PlaceCategory
    image_url: HttpsUrl
    rating: float = Field(ge=0, le=5)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    # Phase 7, both optional: a place imported from OpenStreetMap and then
    # copied into its city's file keeps where it came from:
    #     source: OSM
    #     osmRef: way/24341353
    # Leaving them out means a team place (MANUAL) with no OSM link.
    source: PlaceSource | None = None
    osm_ref: OsmRef | None = None


class BoundsContent(ContentModel):
    """
    The city's area as a box of latitudes and longitudes (Phase 2).

    A box is a rough shape for a city (a real city boundary is a polygon of
    hundreds of points, see Future Improvements in PHASE_2_SUMMARY), but it
    answers "am I in Lisbon?" well enough for a travel guide, and editors can
    write it by hand: read the four edges off any map.

    No city in the catalog crosses the 180th meridian (Fiji, the Aleutians),
    where `west < east` stops being true; the check below would refuse it.
    """

    south: float = Field(ge=-90, le=90)
    west: float = Field(ge=-180, le=180)
    north: float = Field(ge=-90, le=90)
    east: float = Field(ge=-180, le=180)

    def contains(self, latitude: float, longitude: float) -> bool:
        return self.south <= latitude <= self.north and self.west <= longitude <= self.east


class CityContent(ContentModel):
    id: CitySlug
    name: Name
    country: Name
    description: Description
    image_url: HttpsUrl
    travel_tips: list[Tip] = Field(min_length=1, max_length=10)
    time_zone: str
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    bounds: BoundsContent
    places: list[PlaceContent] = Field(min_length=1)

    @field_validator("time_zone")
    @classmethod
    def known_time_zone(cls, value: str) -> str:
        if value not in KNOWN_TIME_ZONES:
            raise ValueError(f"unknown time zone {value!r}; use an IANA name such as Europe/Lisbon")
        return value

    def content_hash(self) -> str:
        """
        SHA-256 of this city's content, places included, in a FIXED form:
        the checked values as JSON with sorted keys, and the places sorted by
        id. So re-indenting the YAML, adding a comment or reordering places
        is "no change", while a fixed typo or a moved pin is a change.

        exclude_none (Phase 7): optional fields that aren't set are left
        out, so adding an optional field to the format doesn't change the
        hash of every existing city (which would make the next import
        bump every city's version, and every phone download every pack).
        """
        data = self.model_dump(mode="json", exclude_none=True)
        data["places"] = sorted(data["places"], key=lambda place: place["id"])
        canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class Content(BaseModel):
    """Every city (with its places), checked. Sorted by id, so the order never depends on the file system."""

    cities: list[CityContent]

    def counts(self) -> dict[str, int]:
        place_count = 0
        for city in self.cities:
            place_count = place_count + len(city.places)
        return {"cities": len(self.cities), "places": place_count}


def _describe(error: ValidationError, file_name: str) -> list[str]:
    """Pydantic's errors as one readable line each: 'lisbon.yaml: places.2.latitude: ...'."""
    lines = []
    for item in error.errors():
        location = ".".join(str(part) for part in item["loc"])
        lines.append(f"{file_name}: {location}: {item['msg']}")
    return lines


def _check_bounds(city: CityContent, file_name: str) -> list[str]:
    bounds = city.bounds
    if bounds.south >= bounds.north or bounds.west >= bounds.east:
        return [f"{file_name}: bounds must have south < north and west < east"]
    if not bounds.contains(city.latitude, city.longitude):
        return [f"{file_name}: the city's centre is outside its bounds"]
    return []


def _check_geography(city: CityContent, file_name: str) -> list[str]:
    problems = _check_bounds(city, file_name)
    bounds = city.bounds
    bounds_usable = bounds.south < bounds.north and bounds.west < bounds.east
    for place in city.places:
        distance = haversine_m(city.latitude, city.longitude, place.latitude, place.longitude)
        # ONE message per mistake: a pin 7,000 km away is also outside the
        # box, but "swapped? lost minus sign?" is the message that helps.
        if distance > MAX_PLACE_DISTANCE_FROM_CITY_M:
            problems.append(
                f"{file_name}: place {place.id!r} is {distance / 1000:.0f} km from {city.name}'s centre "
                f"(max {MAX_PLACE_DISTANCE_FROM_CITY_M // 1000} km). Latitude and longitude swapped? A lost minus sign?"
            )
        elif bounds_usable and not bounds.contains(place.latitude, place.longitude):
            problems.append(f"{file_name}: place {place.id!r} is outside {city.name}'s bounds")

    # Every pair of places once: (0,1), (0,2), (1,2), ... A city has tens of
    # places, so n*n/2 comparisons are nothing.
    for first_index in range(len(city.places)):
        for second_index in range(first_index + 1, len(city.places)):
            first = city.places[first_index]
            second = city.places[second_index]
            distance = haversine_m(first.latitude, first.longitude, second.latitude, second.longitude)
            if distance < MIN_DISTANCE_BETWEEN_PLACES_M:
                problems.append(
                    f"{file_name}: places {first.id!r} and {second.id!r} are {distance:.1f} m apart: copied coordinates?"
                )
    return problems


def city_problems(city: CityContent, source: str) -> list[str]:
    """
    Phase 6: the rules beyond the SHAPE (reserved ids, geography), for one
    city. The admin API checks an edited city with this, so a change made
    through the API obeys exactly the rules a change made in a file does.
    """
    problems = []
    if city.id in RESERVED_IDS:
        problems.append(f"{source}: {city.id!r} is a reserved word (an API path), not a city id")
    for place in city.places:
        if place.id in RESERVED_IDS:
            problems.append(f"{source}: {place.id!r} is a reserved word (an API path), not a place id")
    problems.extend(_check_geography(city, source))
    return problems


def validate_city(data: dict, source: str) -> tuple[CityContent | None, list[str]]:
    """
    Phase 6: check one city given as a dict (built from database rows by
    the admin API): its shape, then city_problems. Returns the city and an
    empty list, or None and every problem found.
    """
    try:
        city = CityContent.model_validate(data)
    except ValidationError as error:
        return None, _describe(error, source)
    problems = city_problems(city, source)
    if problems:
        return None, problems
    return city, []


def load_content(content_dir: Path) -> Content:
    """Read and check every file in content_dir/cities. Raises ContentError listing ALL problems."""
    cities_dir = content_dir / "cities"
    files = sorted(cities_dir.glob("*.yaml"))
    if not files:
        raise ContentError([f"no city files in {cities_dir}"])

    problems: list[str] = []
    cities: list[CityContent] = []
    for path in files:
        try:
            # safe_load: plain YAML only. yaml.load could build arbitrary Python objects.
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as error:
            problems.append(f"{path.name}: not valid YAML: {error}")
            continue
        if not isinstance(raw, dict):
            problems.append(f"{path.name}: expected a city (a mapping of keys)")
            continue

        try:
            city = CityContent.model_validate(raw)
        except ValidationError as error:
            problems.extend(_describe(error, path.name))
            continue

        # Phase 2: /cities/locate and /places/nearby share their paths with
        # /cities/{id} and /places/{id}. A city called "locate" could never be
        # opened, so these words can't be ids.
        if city.id in RESERVED_IDS:
            problems.append(f"{path.name}: {city.id!r} is a reserved word (an API path), not a city id")
        for place in city.places:
            if place.id in RESERVED_IDS:
                problems.append(f"{path.name}: {place.id!r} is a reserved word (an API path), not a place id")

        # The file name IS the id: you find Lisbon in lisbon.yaml, always.
        if path.stem != city.id:
            problems.append(f"{path.name}: the id is {city.id!r}, but the file must be named after it ({city.id}.yaml)")
        problems.extend(_check_geography(city, path.name))
        cities.append(city)

    # Place ids are GLOBAL (a trip stop points at "belem-tower", not at
    # "lisbon/belem-tower"), so they must be unique across all files.
    seen_places: dict[str, str] = {}
    for city in cities:
        for place in city.places:
            if place.id in seen_places:
                problems.append(f"place id {place.id!r} is used in both {seen_places[place.id]}.yaml and {city.id}.yaml")
            else:
                seen_places[place.id] = city.id

    # Phase 7: one OpenStreetMap element is ONE place (a unique index in the
    # database). And `source: OSM` without the element it came from is a
    # place whose credit we couldn't trace.
    seen_refs: dict[str, str] = {}
    for city in cities:
        for place in city.places:
            if place.source == PlaceSource.OSM and place.osm_ref is None:
                problems.append(f"{city.id}.yaml: place {place.id!r} has source OSM but no osmRef")
            if place.osm_ref is None:
                continue
            if place.osm_ref in seen_refs:
                problems.append(f"osmRef {place.osm_ref!r} is used by both {seen_refs[place.osm_ref]!r} and {place.id!r}")
            else:
                seen_refs[place.osm_ref] = place.id

    if problems:
        raise ContentError(problems)

    cities.sort(key=lambda city: city.id)
    return Content(cities=cities)
