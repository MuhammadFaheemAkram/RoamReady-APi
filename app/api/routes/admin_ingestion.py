"""
OpenStreetMap imports and the moderation queue (Phase 7).

Starting an import is ADMIN only (it calls a third party's service on our
behalf); reading runs and reviewing candidates is for EDITORs too.

How and why: app/services/ingestion.py (runs) and
app/services/moderation.py (decisions).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.deps import CurrentUser, DbSession, ModerationServiceDep, require_role
from app.api.params import PageBefore, RowId
from app.models import CandidateStatus, UserRole
from app.schemas.ingestion import (
    CandidateApproval,
    CandidateMerge,
    CandidateOut,
    CandidatePage,
    CandidateRejection,
    ImportRequest,
    ImportRunOut,
    ReviewResult,
)
from app.services.ingestion import request_import

router = APIRouter(prefix="/admin", tags=["Admin: OpenStreetMap"], dependencies=[Depends(require_role(UserRole.EDITOR))])

REVIEW_ERRORS = {
    409: {"description": "CANDIDATE_ALREADY_REVIEWED, CANDIDATE_IS_DUPLICATE, PLACE_ALREADY_LINKED, PLACE_ID_TAKEN, CITY_RETIRED"},
    422: {"description": "CONTENT_RULES (e.g. on top of another place), MERGE_TARGET_REQUIRED"},
}


@router.post(
    "/imports",
    response_model=ImportRunOut,
    status_code=202,
    dependencies=[Depends(require_role(UserRole.ADMIN))],
    responses={409: {"description": "IMPORT_IN_PROGRESS, CITY_RETIRED"}},
)
async def start_import(body: ImportRequest, db: DbSession, user: CurrentUser, service: ModerationServiceDep):
    """
    Queue an OpenStreetMap import of one city (**ADMIN**). 202: the worker
    runs it (about a minute); follow it with `GET /admin/imports/{id}`.
    One open run per city (409 IMPORT_IN_PROGRESS).
    """
    run = await request_import(db, body.city_id, user.id)
    return await service.get_run(run.id)


@router.get("/imports", response_model=list[ImportRunOut])
async def list_imports(
    service: ModerationServiceDep,
    city_id: Annotated[str | None, Query(alias="cityId")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
):
    """Import runs, newest first."""
    return await service.list_runs(city_id, limit)


@router.get("/imports/{run_id}", response_model=ImportRunOut)
async def get_import(run_id: RowId, service: ModerationServiceDep):
    """One run: QUEUED, RUNNING, SUCCEEDED (with its stats) or FAILED (with the reason)."""
    return await service.get_run(run_id)


@router.get("/candidates", response_model=CandidatePage)
async def list_candidates(
    service: ModerationServiceDep,
    city_id: Annotated[str | None, Query(alias="cityId")] = None,
    status: CandidateStatus | None = None,
    before: PageBefore = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
):
    """The moderation queue, newest first. `?status=NEW` is the work to do; DUPLICATEs show what they match."""
    return await service.list_candidates(city_id, status, before, limit)


@router.get("/candidates/{candidate_id}", response_model=CandidateOut)
async def get_candidate(candidate_id: RowId, service: ModerationServiceDep):
    return await service.get_candidate(candidate_id)


@router.post("/candidates/{candidate_id}/approve", response_model=ReviewResult, responses=REVIEW_ERRORS)
async def approve_candidate(candidate_id: RowId, body: CandidateApproval, service: ModerationServiceDep):
    """
    Make the candidate a catalog place (source OSM, credited in the API).
    Send what OpenStreetMap doesn't have: a description, a photo and a
    rating. The city's version goes up and its pack is rebuilt.
    """
    return await service.approve(candidate_id, body)


@router.post("/candidates/{candidate_id}/reject", response_model=ReviewResult, responses=REVIEW_ERRORS)
async def reject_candidate(candidate_id: RowId, body: CandidateRejection, service: ModerationServiceDep):
    """Not for the catalog. Later imports leave it rejected."""
    return await service.reject(candidate_id, body)


@router.post("/candidates/{candidate_id}/merge", response_model=ReviewResult, responses=REVIEW_ERRORS)
async def merge_candidate(candidate_id: RowId, body: CandidateMerge, service: ModerationServiceDep):
    """It's a place we already have (by default the one it matched): link it to this OpenStreetMap element."""
    return await service.merge(candidate_id, body)
