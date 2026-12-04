"""
The PUBLIC catalog (under /api/v1, no login needed):

    GET /cities                      the city cards (Explore)
    GET /cities/{cityId}             one city (City Detail)
    GET /cities/{cityId}/places      its places, best rated first; ?category=FOOD
    GET /places/{placeId}            one place (a deep link, a shared trip's stop)

These are exactly the three calls of the apps' fake services
(TravelApiService.getCities / getCityDetails / getPlaces), so the apps'
7A phase swaps the fake for Retrofit / URLSession and nothing else moves.

Every answer carries caching headers (app/core/http_cache.py):

    ETag: "places-lisbon-all-v3-f1"   Cache-Control: public, max-age=300

and a request with that tag in `If-None-Match` gets **304 Not Modified** (no
body) while Lisbon is still at version 3.

ORDER OF CHECKS: 404 BEFORE 304. "Do you still have the current version of
a city that doesn't exist?" has no good answer: an unknown or retired city
is a 404 whatever the client sends, so a phone learns the city is gone.
"""

from typing import Annotated

from fastapi import APIRouter, Query, Request, Response

from app.api.deps import CatalogServiceDep
from app.core.http_cache import (
    catalog_cache_headers,
    cities_etag,
    city_etag,
    if_none_match_matches,
    not_modified,
    place_etag,
    places_etag,
)
from app.models import PlaceCategory
from app.schemas import CityResponse, PlaceResponse

router = APIRouter(tags=["Catalog"])

NOT_MODIFIED = {304: {"description": "Not Modified: your copy (If-None-Match) is still the current version."}}


@router.get("/cities", response_model=list[CityResponse], responses=NOT_MODIFIED)
async def list_cities(request: Request, response: Response, service: CatalogServiceDep):
    """Every city, A to Z. An empty list on a fresh server (run `scripts/import_content.py`)."""
    etag = cities_etag(await service.catalog_version())
    if if_none_match_matches(request, etag):
        return not_modified(etag)
    response.headers.update(catalog_cache_headers(etag))
    return await service.list_cities()


@router.get("/cities/{city_id}", response_model=CityResponse, responses=NOT_MODIFIED)
async def read_city(city_id: str, request: Request, response: Response, service: CatalogServiceDep):
    """**404** unknown or retired city."""
    city = await service.get_city(city_id)
    etag = city_etag(city.id, city.version)
    if if_none_match_matches(request, etag):
        return not_modified(etag)
    response.headers.update(catalog_cache_headers(etag))
    return city


@router.get("/cities/{city_id}/places", response_model=list[PlaceResponse], responses=NOT_MODIFIED)
async def list_places(
    city_id: str,
    request: Request,
    response: Response,
    service: CatalogServiceDep,
    category: Annotated[PlaceCategory | None, Query(description="Only this category.")] = None,
):
    """Best rated first. **404** unknown or retired city · **422** unknown category."""
    city = await service.city_version(city_id)
    etag = places_etag(city.id, city.version, category)
    if if_none_match_matches(request, etag):
        return not_modified(etag)
    response.headers.update(catalog_cache_headers(etag))
    return await service.list_places(city.id, category)


@router.get("/places/{place_id}", response_model=PlaceResponse, responses=NOT_MODIFIED)
async def read_place(place_id: str, request: Request, response: Response, service: CatalogServiceDep):
    """**404** unknown or retired place (or its city is retired)."""
    place, city_version = await service.get_place(place_id)
    etag = place_etag(place.id, city_version)
    if if_none_match_matches(request, etag):
        return not_modified(etag)
    response.headers.update(catalog_cache_headers(etag))
    return place
