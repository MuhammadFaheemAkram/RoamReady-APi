"""
A traveller's own data, read-only (Phase 3). All need a login, and all
answer `Cache-Control: private, no-store` (the middleware: /me is private).

    GET /me/saved-places         newest first
    GET /me/trips                newest first, with stopCount / visitedCount
    GET /me/trips/{tripId}       one trip and its stops, in order

To CHANGE anything, push operations to /me/sync/push (routes/sync.py):
one write path for online and offline alike.
"""

import uuid

from fastapi import APIRouter

from app.api.deps import TripServiceDep
from app.schemas.sync import SavedPlaceRecord, TripDetail, TripSummary

router = APIRouter(prefix="/me", tags=["My trips"])


@router.get("/saved-places", response_model=list[SavedPlaceRecord])
async def list_saved_places(service: TripServiceDep):
    return await service.list_saved_places()


@router.get("/trips", response_model=list[TripSummary])
async def list_trips(service: TripServiceDep):
    return await service.list_trips()


@router.get("/trips/{trip_id}", response_model=TripDetail)
async def read_trip(trip_id: uuid.UUID, service: TripServiceDep):
    """**404** unknown, deleted, or someone else's trip."""
    return await service.get_trip(trip_id)
