"""
Phase 5's shapes: a trip's route, and the two PROPOSALS (optimize, split-days).

DISTANCES ARE WHOLE METRES. "1,284.6 m" pretends to a precision a
straight-line estimate doesn't have; the apps format metres in the
traveller's unit ("1.3 km", "0.8 mi").

A PROPOSAL IS A LIST OF OPERATIONS. /optimize and /split-days change
nothing on the server. They answer with the MOVE_STOP / SET_STOP_DAY
operations that WOULD apply them, in the exact shape /me/sync/push takes,
minus the opId. The app shows "Save 1.2 km?", and on "Apply" adds an opId
to each and pushes them: they sync to every member like any edit, and the
app's Undo can reverse them like a drag.
"""

import uuid
from typing import Annotated, Literal

from pydantic import ConfigDict, Field

from app.schemas.common import CamelModel
from app.schemas.sync import DayIndex


class RouteTotals(CamelModel):
    distance_m: int = Field(description="Straight-line metres, added up leg by leg.")
    walking_m: int = Field(description="An ESTIMATE of the walk: the straight line x 1.3 (streets aren't straight).")
    walking_minutes: int = Field(description="At 4.8 km/h, rounded up. Show it as an estimate (\"~25 min\").")


class RouteStop(CamelModel):
    stop_id: uuid.UUID
    name: str
    latitude: float
    longitude: float
    day_index: int | None
    visited: bool


class RouteLeg(RouteTotals):
    from_stop_id: uuid.UUID
    to_stop_id: uuid.UUID


class RouteResponse(CamelModel):
    trip_id: uuid.UUID
    day_index: int | None = Field(description="The day asked for; null = the whole trip.")
    stops: list[RouteStop] = Field(description="In the trip's order.")
    legs: list[RouteLeg] = Field(description="One fewer than the stops: stop 1 -> 2, 2 -> 3...")
    totals: RouteTotals


class OptimizeRequest(CamelModel):
    model_config = ConfigDict(extra="forbid")

    day_index: DayIndex | None = Field(
        default=None, description="Optimize only this day's stops. Left out: all the trip's stops."
    )
    start_stop_id: uuid.UUID | None = Field(
        default=None,
        description="Where the walk starts (it stays first). Left out: the stop that is first now.",
    )


class MoveStopProposal(CamelModel):
    """Push it as a MOVE_STOP operation (add an opId)."""

    type: Literal["MOVE_STOP"] = "MOVE_STOP"
    stop_id: uuid.UUID
    sort_key: str


class SetStopDayProposal(CamelModel):
    """Push it as a SET_STOP_DAY operation (add an opId)."""

    type: Literal["SET_STOP_DAY"] = "SET_STOP_DAY"
    stop_id: uuid.UUID
    day_index: int | None


ProposedOperation = Annotated[MoveStopProposal | SetStopDayProposal, Field(discriminator="type")]


class OptimizeResponse(CamelModel):
    trip_id: uuid.UUID
    day_index: int | None
    order: list[uuid.UUID] = Field(description="The proposed order of the stops in scope.")
    before: RouteTotals = Field(description="The current order.")
    after: RouteTotals = Field(description="The proposed order. Never longer than before.")
    saved_m: int = Field(description="before.walkingM - after.walkingM. 0: the current order is already the best found.")
    operations: list[MoveStopProposal] = Field(
        description="The fewest MOVE_STOPs that give this order (empty: nothing to change)."
    )


class ProposedDay(CamelModel):
    day_index: int
    stop_ids: list[uuid.UUID] = Field(description="In walking order.")
    totals: RouteTotals


class SplitDaysResponse(CamelModel):
    trip_id: uuid.UUID
    day_count: int
    days: list[ProposedDay] = Field(description="Every day of the trip, in order (a day can be empty).")
    operations: list[ProposedOperation] = Field(
        description="SET_STOP_DAYs for the stops changing day, then the fewest MOVE_STOPs for the "
        "walking order. Empty: the trip is already planned like this."
    )
