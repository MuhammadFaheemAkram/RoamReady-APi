"""
The admin catalog (Phase 6): EDITOR and ADMIN accounts change cities and
places. Travellers get 403. Every write needs If-Match (the ETag of the
last GET): 428 without it, 412 if someone else changed the row meanwhile.

How and why: app/services/catalog_admin.py.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response

from app.api.deps import CatalogAdminServiceDep, require_role
from app.api.params import PageBefore
from app.models import UserRole
from app.schemas.admin import AuditPage, CityAdmin, CityUpdate, PlaceAdmin, PlaceCreate, PlaceUpdate

router = APIRouter(prefix="/admin", tags=["Admin: catalog"], dependencies=[Depends(require_role(UserRole.EDITOR))])

IfMatch = Annotated[str | None, Header(description="The ETag from your last GET of this city or place.")]
WRITE_ERRORS = {
    409: {"description": "PLACE_ID_TAKEN, LAST_PLACE, CITY_RETIRED"},
    412: {"description": "PRECONDITION_FAILED: changed since your GET"},
    428: {"description": "PRECONDITION_REQUIRED: no If-Match"},
}


@router.get("/cities", response_model=list[CityAdmin])
async def admin_list_cities(service: CatalogAdminServiceDep):
    """Every city, retired ones too, with its newest pack."""
    return await service.list_cities()


@router.get("/cities/{city_id}", response_model=CityAdmin)
async def admin_get_city(city_id: str, response: Response, service: CatalogAdminServiceDep):
    city, etag = await service.get_city(city_id)
    response.headers["ETag"] = etag
    return city


@router.patch("/cities/{city_id}", response_model=CityAdmin, responses=WRITE_ERRORS)
async def admin_update_city(
    city_id: str, body: CityUpdate, response: Response, service: CatalogAdminServiceDep, if_match: IfMatch = None
):
    """
    Send only what changes. The whole city is checked with the content
    files' rules (**422 CONTENT_RULES**, every problem listed). The city's
    version goes up, its pack is rebuilt, and an audit row is written.
    """
    city, etag = await service.update_city(city_id, body, if_match)
    response.headers["ETag"] = etag
    return city


@router.get("/cities/{city_id}/places", response_model=list[PlaceAdmin])
async def admin_list_places(city_id: str, service: CatalogAdminServiceDep):
    """Every place of the city, retired ones too, A to Z."""
    return await service.list_places(city_id)


@router.post("/cities/{city_id}/places", response_model=PlaceAdmin, status_code=201, responses=WRITE_ERRORS)
async def admin_create_place(city_id: str, body: PlaceCreate, response: Response, service: CatalogAdminServiceDep):
    """A new place. Its id is permanent and global (**409 PLACE_ID_TAKEN**, retired places included)."""
    place, etag = await service.create_place(city_id, body)
    response.headers["ETag"] = etag
    return place


@router.get("/places/{place_id}", response_model=PlaceAdmin)
async def admin_get_place(place_id: str, response: Response, service: CatalogAdminServiceDep):
    place, etag = await service.get_place(place_id)
    response.headers["ETag"] = etag
    return place


@router.patch("/places/{place_id}", response_model=PlaceAdmin, responses=WRITE_ERRORS)
async def admin_update_place(
    place_id: str, body: PlaceUpdate, response: Response, service: CatalogAdminServiceDep, if_match: IfMatch = None
):
    """
    Edit a place, or retire / restore it with `status`. A city keeps at
    least one listed place (**409 LAST_PLACE**).
    """
    place, etag = await service.update_place(place_id, body, if_match)
    response.headers["ETag"] = etag
    return place


@router.get("/audit", response_model=AuditPage)
async def admin_audit(
    service: CatalogAdminServiceDep,
    city_id: Annotated[str | None, Query(alias="cityId")] = None,
    before: PageBefore = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
):
    """Who changed what, newest first. `?before=` = the previous page's `nextBefore`."""
    return await service.audit(city_id, before, limit)
