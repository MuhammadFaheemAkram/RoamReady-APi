"""
Trip planning (Phase 5): a trip's walking route, and two proposals.

    GET  /me/trips/{tripId}/route          ?day=2 for one day       any member
    POST /me/trips/{tripId}/optimize       {"dayIndex": 2}          owner / editors
    POST /me/trips/{tripId}/split-days                               owner / editors

Proposals change nothing: they answer with operations for /me/sync/push
(app/services/planning_service.py says why).
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Query

from app.api.deps import PlanningServiceDep
from app.domain.trip_days import MAX_TRIP_DAYS
from app.schemas.planning import OptimizeRequest, OptimizeResponse, RouteResponse, SplitDaysResponse

router = APIRouter(prefix="/me/trips", tags=["Trip planning"])

NO_DATES = {409: {"description": "TRIP_HAS_NO_DATES: the trip needs dates for days."}}


@router.get("/{trip_id}/route", response_model=RouteResponse, responses=NO_DATES)
async def trip_route(
    trip_id: uuid.UUID,
    service: PlanningServiceDep,
    day: Annotated[int | None, Query(ge=1, le=MAX_TRIP_DAYS, description="Only this day's stops.")] = None,
):
    """
    The stops in the trip's order, each leg's straight-line distance and an
    estimated walk (x 1.3, at 4.8 km/h). **404** not a member.
    **422 DAY_OUT_OF_RANGE** past the trip's last day.
    """
    return await service.route(trip_id, day)


@router.post("/{trip_id}/optimize", response_model=OptimizeResponse, responses=NO_DATES)
async def optimize_trip(trip_id: uuid.UUID, service: PlanningServiceDep, body: OptimizeRequest | None = None):
    """
    A shorter walking order (nearest neighbour + 2-opt; the start stays
    first), as the fewest MOVE_STOP operations. Nothing changes until the
    app pushes them. **403 INSUFFICIENT_ROLE** for viewers.
    """
    return await service.optimize(trip_id, body or OptimizeRequest())


@router.post("/{trip_id}/split-days", response_model=SplitDaysResponse, responses=NO_DATES)
async def split_trip_days(trip_id: uuid.UUID, service: PlanningServiceDep):
    """
    Spread the stops over the trip's days: nearby stops on the same day,
    the same number of stops each day (give or take one), each day in
    walking order. Answers SET_STOP_DAY and MOVE_STOP operations to push.
    **409 TRIP_HAS_NO_DATES**. **403 INSUFFICIENT_ROLE** for viewers.
    """
    return await service.split_days(trip_id)
