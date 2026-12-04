"""
GET /search?q=eifel&lat=48.86&lng=2.29&limit=10   (public, Phase 2)

One search box, two groups in the answer, so the apps can show
"Cities" and "Places" sections:

    {"query": "eifel", "cities": [], "places": [{"name": "Eiffel Tower", "score": 0.85, "distanceM": 1210, ...}]}

How matching and scoring work: app/services/search_service.py.

VALIDATION (422, the usual VALIDATION_ERROR shape)
  - q: 2 to 100 characters AFTER trimming and collapsing spaces
    ("  a " is one character: too short to mean anything);
  - lat and lng: both or neither. One without the other is a client bug,
    and silently ignoring it would hide that bug.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from fastapi.exceptions import RequestValidationError

from app.api.deps import SearchServiceDep, geo_rate_limit
from app.core.http_cache import GEO_CACHE_CONTROL
from app.schemas.geo import SearchResponse
from app.services.search_service import normalize_query

router = APIRouter(tags=["Search"], dependencies=[Depends(geo_rate_limit)])

MIN_QUERY_LENGTH = 2
MAX_QUERY_LENGTH = 100


def _invalid(field: str, message: str) -> RequestValidationError:
    """The same 422 FastAPI gives for a bad parameter, for checks it can't express."""
    return RequestValidationError([{"loc": ("query", field), "msg": message, "type": "value_error"}])


@router.get(
    "/search",
    response_model=SearchResponse,
    responses={429: {"description": "Too many requests from your address: wait `Retry-After` seconds."}},
)
async def search(
    response: Response,
    service: SearchServiceDep,
    q: Annotated[str, Query(max_length=200, description="What the traveller typed. Typos and accents are fine.")],
    latitude: Annotated[
        float | None, Query(alias="lat", ge=-90, le=90, description="Optional: put results near this point first.")
    ] = None,
    longitude: Annotated[float | None, Query(alias="lng", ge=-180, le=180)] = None,
    limit: Annotated[int, Query(ge=1, le=30, description="At most this many cities, and this many places.")] = 10,
):
    query = normalize_query(q)
    if len(query) < MIN_QUERY_LENGTH or len(query) > MAX_QUERY_LENGTH:
        raise _invalid("q", f"Type {MIN_QUERY_LENGTH} to {MAX_QUERY_LENGTH} characters.")
    if (latitude is None) != (longitude is None):
        raise _invalid("lat", "Send lat and lng together, or neither.")

    response.headers["Cache-Control"] = GEO_CACHE_CONTROL
    return await service.search(query, latitude, longitude, limit)
