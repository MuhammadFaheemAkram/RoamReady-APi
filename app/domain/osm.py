"""
OPENSTREETMAP, THE PURE PART (Phase 7): from OSM's raw elements to places
we could list. No HTTP, no database: everything here is a plain function,
tested with real recorded data (tests/fixtures/overpass_lisbon.json).

WHAT OPENSTREETMAP GIVES US
An "element" is a node (a point), a way (a line or an area: a building, a
park) or a relation (a group). Each has free-form TAGS written by
volunteers:

    {"type": "way", "id": 24341353,
     "center": {"lat": 38.6916, "lon": -9.2159},       <- ways have no lat/lon of
     "tags": {"name": "Torre de Belém",                   their own: we ask for
              "name:en": "Tower of Belém",                their centre (`out center`)
              "tourism": "attraction", "historic": "yes",
              "wikidata": "Q207451"}}

Free-form means messy. Real examples from Lisbon's data:
  - the name is Portuguese, the English one is in `name:en` (if anyone added it);
  - a HOTEL in an old palace is tagged `historic=castle` (it's still a hotel);
  - a pastry shop is tagged `tourism=attraction` (it's still food);
  - the same museum can be a node AND its building's way.
So: we choose the name carefully, map tags to OUR six categories with
explicit rules (in priority order), rank by how notable a place looks, and
collapse obvious node/way pairs. What's left is still only a CANDIDATE:
an editor decides (app/services/ingestion.py).

Kotlin analogy: a mapper from a messy network DTO to a clean domain model,
returning null (and a reason) for what can't be mapped.
"""

import math
import re
import unicodedata
from dataclasses import dataclass, field

from app.domain.content import RESERVED_IDS
from app.domain.geo import haversine_m
from app.models.enums import PlaceCategory

# ODbL asks for this credit wherever the data is shown.
OSM_ATTRIBUTION = "© OpenStreetMap contributors"

# Two elements with the same name this close are one place (a museum node
# inside its museum building). The same radius decides "a duplicate of a
# catalog place" in the database (app/services/ingestion.py).
DUPLICATE_RADIUS_M = 150

# The tags we keep on a candidate: what an editor needs to decide, nothing
# else (an element can have 50 tags of addresses, sources, notes...).
KEPT_TAGS = (
    "name",
    "name:en",
    "int_name",
    "tourism",
    "historic",
    "leisure",
    "amenity",
    "shop",
    "wikidata",
    "wikipedia",
    "website",
    "opening_hours",
    "addr:street",
    "addr:housenumber",
)

# ------------------------------------------------------------------ the query

# What we ask Overpass for, per city box. Every line needs a `name` AND a
# `wikidata` link: an element someone linked to Wikidata is usually a real,
# notable sight, not every bench and kiosk in the city.
QUERY_SELECTORS = (
    '["tourism"~"^(museum|gallery|attraction|viewpoint|zoo|aquarium|theme_park|artwork)$"]',
    '["historic"~"^(monument|castle|memorial|ruins|fort|palace|archaeological_site|monastery)$"]',
    '["leisure"~"^(park|garden|nature_reserve)$"]',
    '["amenity"~"^(marketplace|food_court|theatre|arts_centre)$"]',
    '["shop"~"^(mall|department_store)$"]',
)


def build_query(south: float, west: float, north: float, east: float, limit: int, timeout_seconds: int) -> str:
    """
    Overpass QL for one city box. `out center tags N`: tags, a centre for
    ways and relations (no geometry: we only need a point), at most N.
    Overpass reads the box as (south, west, north, east).
    """
    box = f"({south},{west},{north},{east})"
    lines = [f"[out:json][timeout:{timeout_seconds}];", "("]
    for selector in QUERY_SELECTORS:
        lines.append(f'  nwr{selector}["name"]["wikidata"]{box};')
    lines.append(");")
    lines.append(f"out center tags {limit};")
    return "\n".join(lines)


# ------------------------------------------------------------------ names and categories


def fold(text: str) -> str:
    """'Torre de Belém ' -> 'torre de belem': no accents, lower case, single spaces (like roam_fold in SQL)."""
    decomposed = unicodedata.normalize("NFKD", text)
    letters = []
    for character in decomposed:
        if not unicodedata.combining(character):
            letters.append(character)
    return " ".join("".join(letters).lower().split())


def display_name(tags: dict) -> str | None:
    """
    The name travellers read: English if someone added one (the apps are in
    English), then the international name, then the local name.
    """
    for key in ("name:en", "int_name", "name"):
        value = tags.get(key)
        if isinstance(value, str):
            value = " ".join(value.split())
            if 2 <= len(value) <= 120:
                return value
    return None


LODGING = {"hotel", "hostel", "guest_house", "apartment", "motel", "chalet", "camp_site"}
FOOD_SHOPS = {"pastry", "bakery", "confectionery", "chocolate", "deli", "coffee", "tea", "wine"}


def category_for(tags: dict) -> PlaceCategory | None:
    """
    Our six categories from OSM's tags. The ORDER of the rules is the
    point: an element often has several (a museum in a castle, a pastry
    shop that is also an "attraction"), and the first rule that matches wins.
    None = not a sight we list (a hotel, whatever else it's tagged).
    """
    tourism = tags.get("tourism")
    if tourism in ("museum", "gallery"):
        return PlaceCategory.MUSEUM
    if tourism in LODGING:
        return None
    amenity = tags.get("amenity")
    shop = tags.get("shop")
    if amenity in ("marketplace", "food_court", "restaurant", "cafe") or shop in FOOD_SHOPS:
        return PlaceCategory.FOOD
    if amenity in ("theatre", "arts_centre") or tourism == "artwork":
        return PlaceCategory.CULTURE
    if shop in ("mall", "department_store"):
        return PlaceCategory.SHOPPING
    if tags.get("leisure") in ("park", "garden", "nature_reserve") or tourism in ("zoo", "aquarium"):
        return PlaceCategory.NATURE
    if tags.get("historic") or tourism in ("attraction", "viewpoint", "theme_park"):
        return PlaceCategory.LANDMARK
    return None


def notability(tags: dict) -> float:
    """
    A rough "how much of a sight is this?" score, to keep the best N when a
    city has hundreds. Signs that people care about a place: a Wikipedia
    article, an English name, opening hours, a website.
    """
    score = 0.0
    if tags.get("wikipedia"):
        score = score + 3
    if tags.get("name:en"):
        score = score + 2
    if tags.get("tourism") in ("museum", "attraction", "viewpoint"):
        score = score + 1
    if tags.get("opening_hours"):
        score = score + 0.5
    if tags.get("website"):
        score = score + 0.5
    return score


# ------------------------------------------------------------------ elements -> places


@dataclass
class RawPlace:
    """One OSM element we could list, before an editor has seen it."""

    osm_ref: str  # "way/24341353"
    name: str
    category: PlaceCategory
    latitude: float
    longitude: float
    tags: dict = field(default_factory=dict)
    score: float = 0.0


def _position(element: dict) -> tuple[float, float] | None:
    """A node has lat/lon; a way or relation has a `center` (we asked for `out center`)."""
    source = element
    if element.get("type") != "node":
        source = element.get("center") or {}
    latitude = source.get("lat")
    longitude = source.get("lon")
    if not isinstance(latitude, (int, float)) or not isinstance(longitude, (int, float)):
        return None
    if not (math.isfinite(latitude) and math.isfinite(longitude)):
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    return float(latitude), float(longitude)


def parse_element(element: object) -> tuple[RawPlace | None, str | None]:
    """
    One element -> (a place, None) or (None, why not). The reasons are
    counted in the run's stats, so "we fetched 300 and staged 180" can be
    explained: "62 not a sight, 3 no name...".
    """
    if not isinstance(element, dict):
        return None, "malformed"
    element_type = element.get("type")
    element_id = element.get("id")
    if element_type not in ("node", "way", "relation") or not isinstance(element_id, int) or element_id <= 0:
        return None, "malformed"
    tags = element.get("tags")
    if not isinstance(tags, dict):
        return None, "malformed"
    name = display_name(tags)
    if name is None:
        return None, "no_name"
    position = _position(element)
    if position is None:
        return None, "no_position"
    category = category_for(tags)
    if category is None:
        return None, "not_a_sight"
    kept = {}
    for key in KEPT_TAGS:
        value = tags.get(key)
        if isinstance(value, str):
            kept[key] = value[:300]
    return (
        RawPlace(
            osm_ref=f"{element_type}/{element_id}",
            name=name,
            category=category,
            latitude=position[0],
            longitude=position[1],
            tags=kept,
            score=notability(tags),
        ),
        None,
    )


def collapse_duplicates(places: list[RawPlace]) -> tuple[list[RawPlace], int]:
    """
    The same sight mapped twice (a node for the museum, a way for its
    building): same folded name, within DUPLICATE_RADIUS_M. Keep the more
    notable one (ties: the lower ref, so the result never depends on the
    order Overpass happened to send). Returns (kept, how many were dropped).

    Plain loops, O(n²): n is at most a few hundred per city.
    """
    ordered = sorted(places, key=lambda place: (-place.score, place.osm_ref))
    kept: list[RawPlace] = []
    dropped = 0
    for place in ordered:
        is_copy = False
        for other in kept:
            if fold(other.name) != fold(place.name):
                continue
            if haversine_m(other.latitude, other.longitude, place.latitude, place.longitude) <= DUPLICATE_RADIUS_M:
                is_copy = True
                break
        if is_copy:
            dropped = dropped + 1
        else:
            kept.append(place)
    return kept, dropped


def most_notable(places: list[RawPlace], limit: int) -> list[RawPlace]:
    """The `limit` most notable places (ties by ref: deterministic)."""
    ordered = sorted(places, key=lambda place: (-place.score, place.osm_ref))
    return ordered[:limit]


# ------------------------------------------------------------------ place ids


def slugify(text: str) -> str:
    """'Tower of Belém' -> 'tower-of-belem' (our place-id shape: a-z, 0-9, single dashes)."""
    slug = re.sub(r"[^a-z0-9]+", "-", fold(text)).strip("-")
    return slug[:70].rstrip("-")


def suggest_place_id(name: str, city_id: str, taken: set[str]) -> str:
    """
    A readable, unused id for an approved candidate: 'tower-of-belem', or
    'lisbon-tower-of-belem' if that's taken (another city has one), then
    '-2', '-3'... An editor can always send their own id instead.
    """
    base = slugify(name)
    if len(base) < 2:
        base = "place"
    candidates = [base, f"{city_id}-{base}"[:80].rstrip("-")]
    for candidate in candidates:
        if candidate not in taken and candidate not in RESERVED_IDS:
            return candidate
    number = 2
    while True:
        candidate = f"{candidates[1][:75]}-{number}"
        if candidate not in taken:
            return candidate
        number = number + 1
