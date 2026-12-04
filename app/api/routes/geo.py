"""
WHERE questions (Phase 2), public like the catalog:

    GET /places/nearby?lat=38.7139&lng=-9.1394&radiusM=2000&category=MUSEUM&limit=20
    GET /cities/locate?lat=38.7139&lng=-9.1394

THE ORDER OF ROUTERS MATTERS. FastAPI tries routes in the order they were
added. If the catalog router came first, `GET /cities/locate` would match
`/cities/{city_id}` with city_id = "locate" and answer 404 "City not found".
So app/api/router.py includes THIS router before the catalog's, and
app/domain/content.py refuses "locate", "nearby" and "search" as ids.

Both share a rate limit per IP address (120 a minute, app/core/rate_limit.py):
they're public and each one is a real query.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response

from app.api.deps import GeoServiceDep, geo_rate_limit
from app.core.http_cache import GEO_CACHE_CONTROL
from app.models import PlaceCategory
from app.schemas.geo import LocateResponse, NearbyPlace

router = APIRouter(tags=["Nearby"], dependencies=[Depends(geo_rate_limit)])

RATE_LIMITED = {429: {"description": "Too many requests from your address: wait `Retry-After` seconds."}}

# The point the phone sends. The ranges ARE the validation: lat=95 is a 422,
# never a strange PostGIS error.
Latitude = Annotated[float, Query(alias="lat", ge=-90, le=90, description="Decimal degrees, -90..90.", examples=[38.7139])]
Longitude = Annotated[
    float, Query(alias="lng", ge=-180, le=180, description="Decimal degrees, -180..180.", examples=[-9.1394])
]


@router.get("/places/nearby", response_model=list[NearbyPlace], responses=RATE_LIMITED)
async def nearby_places(
    response: Response,
    service: GeoServiceDep,
    latitude: Latitude,
    longitude: Longitude,
    radius_m: Annotated[
        int, Query(alias="radiusM", ge=1, le=50_000, description="Metres, up to 50 km.")
    ] = 2_000,
    category: Annotated[PlaceCategory | None, Query(description="Only this category.")] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
):
    """
    Places within `radiusM` metres of the point, **nearest first**, each with
    its `distanceM` and `cityName`. An empty list when nothing is near (the
    middle of the ocean is a valid place to stand).
    """
    response.headers["Cache-Control"] = GEO_CACHE_CONTROL
    return await service.nearby(latitude, longitude, radius_m, category, limit)


@router.get("/cities/locate", response_model=LocateResponse, responses=RATE_LIMITED)
async def locate_city(response: Response, service: GeoServiceDep, latitude: Latitude, longitude: Longitude):
    """
    Which city is this point in? `match` says how sure:

    - **INSIDE**: inside the city's area;
    - **NEARBY**: outside every city, within 50 km of one (the airport, a day trip);
    - **NONE**: no city of the catalog near here (`city` and `distanceM` are null).

    Always 200: "not in any city" is an answer, not an error.
    """
    response.headers["Cache-Control"] = GEO_CACHE_CONTROL
    return await service.locate(latitude, longitude)
