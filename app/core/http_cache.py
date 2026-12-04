"""
HTTP CACHING for the catalog: ETag, If-None-Match, 304 and Cache-Control.
(From DevJourney, with one ETag per CITY instead of one per catalog.)

The catalog is read constantly (every app start, every "Sync all") and
changes rarely (when the content files are imported). HTTP has a built-in
answer for that shape of data, and every client already speaks it
(OkHttp's cache, URLSession's URLCache, browsers, CDNs):

    1st request    GET /api/v1/cities/lisbon/places
                   200 + Lisbon's places
                   ETag: "places-lisbon-all-v3-f1"   <- "Lisbon, version 3"
                   Cache-Control: public, max-age=300

    within 5 min   the phone's HTTP cache answers by itself: no request at all

    later          GET /api/v1/cities/lisbon/places
                   If-None-Match: "places-lisbon-all-v3-f1"
                   304 Not Modified, NO body          <- "still current"

    after an editor fixes a Lisbon typo (Lisbon -> version 4)
                   200 + the new places, ETag "places-lisbon-all-v4-f1"
                   (and Kyoto, untouched, still answers 304)

THE ETAG IS A VERSION, NOT A HASH OF THE BODY
The server doesn't have to BUILD the answer to know whether it changed:
the 304 path is one tiny query ("which version is Lisbon at?") and no JSON.

THE PARTS OF A TAG
    "places-lisbon-all-v3-f1"
     |      |      |   |  '- the response FORMAT: bump CATALOG_FORMAT when the
     |      |      |   |     JSON shape changes (a new field), or phones would
     |      |      |   |     keep the old shape forever behind 304s
     |      |      |   '- the city's content_version
     |      |      '- the filter (?category=FOOD -> "food"): a different answer
     |      '- which city
     '- which kind of answer

STRONG vs WEAK
Ours are strong ("..."): the same version + format + URL always produce the
same bytes. For If-None-Match, HTTP compares WEAKLY (RFC 9110 13.1.2):
W/"x" matches "x", so a proxy that weakened our tag still gets 304s.

Cache-Control: public, max-age=300
  public      a shared cache (a CDN in front of the API) may store it: the
              catalog is the same for everyone and contains nothing personal
  max-age     clients may reuse it for 5 minutes without asking. The cost:
              an edit reaches phones up to 5 minutes late. Fine for a
              travel guide; never do this for personal data.
"""

from fastapi import Request, Response

from app.core.config import settings
from app.models.enums import PlaceCategory

# Bump when the JSON shape of the catalog responses changes (see above).
CATALOG_FORMAT = 1


def cities_etag(catalog_version: int) -> str:
    """GET /cities: changes when ANY city changes."""
    return f'"cities-v{catalog_version}-f{CATALOG_FORMAT}"'


def city_etag(city_id: str, city_version: int) -> str:
    """GET /cities/{id}."""
    return f'"city-{city_id}-v{city_version}-f{CATALOG_FORMAT}"'


def places_etag(city_id: str, city_version: int, category: PlaceCategory | None) -> str:
    """GET /cities/{id}/places?category=: one tag per filter."""
    if category is None:
        which = "all"
    else:
        which = category.value.lower()
    return f'"places-{city_id}-{which}-v{city_version}-f{CATALOG_FORMAT}"'


def place_etag(place_id: str, city_version: int) -> str:
    """GET /places/{id}: a place changes only together with its city's version."""
    return f'"place-{place_id}-v{city_version}-f{CATALOG_FORMAT}"'


def _opaque(tag: str) -> str:
    """W/"abc" -> "abc" (weak comparison ignores the W/ prefix)."""
    tag = tag.strip()
    if tag.startswith("W/"):
        return tag[2:]
    return tag


def if_none_match_matches(request: Request, etag: str) -> bool:
    """
    True when the client already has this version. The header may list
    several tags ("a", "b") or be "*" (= "any version you have").
    """
    header = request.headers.get("if-none-match")
    if header is None:
        return False
    if header.strip() == "*":
        return True
    for candidate in header.split(","):
        if _opaque(candidate) == etag:
            return True
    return False


def catalog_cache_headers(etag: str) -> dict[str, str]:
    """The headers every catalog answer carries, the 200s AND the 304s."""
    return {
        "ETag": etag,
        "Cache-Control": f"public, max-age={settings.catalog_max_age_seconds}",
    }


def not_modified(etag: str) -> Response:
    """304: no body, but the same validators (RFC 9110 15.4.5)."""
    return Response(status_code=304, headers=catalog_cache_headers(etag))


# ---------------------------------------------------------------- Phase 2
# Nearby, locate and search answers depend on WHERE the traveller is. They
# are NOT shared-cacheable: a CDN keeping "places near 38.7139,-9.1394" would
# store people's positions and almost never get the same URL twice. So:
#   private    -> only the phone itself may keep it;
#   max-age=60 -> a phone that asks again within a minute (the map wiggled
#                 back) reuses its copy. A minute is short enough that a
#                 catalog change shows up quickly.
# No ETag: the answer is cheap to compute and rarely asked twice exactly.
GEO_CACHE_CONTROL = "private, max-age=60"
