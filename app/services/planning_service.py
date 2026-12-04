"""
PlanningService: a trip's route, and proposals to improve it (Phase 5).

    GET  /me/trips/{id}/route?day=2    legs, totals, walking estimate     VIEW (any member)
    POST /me/trips/{id}/optimize       a shorter order, as MOVE_STOPs     EDIT (owner, editors)
    POST /me/trips/{id}/split-days     stops spread over the trip's days  EDIT

THE SERVER PROPOSES, THE APP DISPOSES. Optimize and split-days WRITE
NOTHING. Why not just apply the new order on the server?
  - the traveller decides: the app shows "Save 1.2 km?" first;
  - one write path: applied as ordinary operations, the change goes
    through the same checks, locks, history and push as a drag in the
    app, and every member's phone pulls it like any edit;
  - Undo: the app reverses MOVE_STOPs the same way it reverses a drag.
    A server-side "optimize" would be a second kind of change to undo.
  - offline: the app keeps the proposal's operations in its outbox like
    any other, if the network drops right after "Apply".

Why EDIT for proposals that change nothing? A viewer couldn't push them;
answering 403 up front lets the app hide the button instead of showing a
proposal that fails on Apply.

THE MATHS is in app/domain/route_planning.py (nearest neighbour, 2-opt,
route-first-cluster-second) and app/domain/reorder.py (the fewest moves).
Pure functions: this service only loads the stops and shapes the answer.

CPU IN AN ASYNC SERVER. 2-opt is plain Python on the event loop. With at
most 100 stops it takes a few milliseconds (tests/test_route_planning.py
measures 100 stops), shorter than the database round trips around it.
If trips could have thousands of stops, it would move to a thread
(asyncio.to_thread) or a worker job.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BusinessRuleError, ConflictError
from app.domain.reorder import new_keys
from app.domain.route_planning import (
    Point,
    RouteTotals,
    distance_matrix,
    optimize_order,
    path_length,
    route_legs,
    split_into_days,
    totals_for,
)
from app.domain.trip_days import day_count
from app.models import Trip, TripStop, User
from app.schemas.planning import (
    MoveStopProposal,
    OptimizeRequest,
    OptimizeResponse,
    ProposedDay,
    RouteLeg,
    RouteResponse,
    RouteStop,
    SetStopDayProposal,
    SplitDaysResponse,
)
from app.schemas.planning import RouteTotals as RouteTotalsOut
from app.services.trip_access import Need, require_access
from app.services.trip_service import live_stops_in_order


class TripHasNoDatesError(ConflictError):
    code = "TRIP_HAS_NO_DATES"


class DayOutOfRangeError(BusinessRuleError):
    code = "DAY_OUT_OF_RANGE"


class StartStopNotFoundError(BusinessRuleError):
    code = "START_STOP_NOT_FOUND"


def _metres(value: float) -> int:
    return round(value)


def _totals_out(totals: RouteTotals) -> RouteTotalsOut:
    return RouteTotalsOut(
        distance_m=_metres(totals.straight_m),
        walking_m=_metres(totals.walking_m),
        walking_minutes=totals.walking_minutes,
    )


def _point(stop: TripStop) -> Point:
    return Point(key=stop.id, latitude=stop.latitude, longitude=stop.longitude)


def _straight_length(stops: list[TripStop]) -> float:
    """The straight-line length of walking `stops` in the order given."""
    total = 0.0
    for leg in route_legs([_point(stop) for stop in stops]):
        total = total + leg.straight_m
    return total


def _check_day(trip: Trip, day_index: int | None) -> None:
    if day_index is None:
        return
    if trip.start_date is None:
        raise TripHasNoDatesError("This trip has no dates, so no days yet.")
    days = day_count(trip.start_date, trip.end_date)
    if day_index > days:
        raise DayOutOfRangeError(f"This trip has {days} day(s); there is no day {day_index}.")


class PlanningService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user

    async def _stops(self, trip_id: uuid.UUID, day_index: int | None) -> list[TripStop]:
        """The trip's live stops in order; only that day's when a day is given."""
        stops = []
        for stop in (await self.db.scalars(live_stops_in_order(trip_id))).all():
            if day_index is None or stop.day_index == day_index:
                stops.append(stop)
        return stops

    # ------------------------------------------------------------------ route

    async def route(self, trip_id: uuid.UUID, day_index: int | None) -> RouteResponse:
        access = await require_access(self.db, trip_id, self.user.id, Need.VIEW)
        _check_day(access.trip, day_index)
        stops = await self._stops(trip_id, day_index)

        legs = []
        straight_total = 0.0
        for leg in route_legs([_point(stop) for stop in stops]):
            straight_total = straight_total + leg.straight_m
            legs.append(
                RouteLeg(
                    from_stop_id=stops[leg.from_index].id,
                    to_stop_id=stops[leg.to_index].id,
                    distance_m=_metres(leg.straight_m),
                    walking_m=_metres(leg.walking_m),
                    walking_minutes=leg.walking_minutes,
                )
            )
        route_stops = []
        for stop in stops:
            route_stops.append(
                RouteStop(
                    stop_id=stop.id,
                    name=stop.name,
                    latitude=stop.latitude,
                    longitude=stop.longitude,
                    day_index=stop.day_index,
                    visited=stop.visited,
                )
            )
        return RouteResponse(
            trip_id=trip_id,
            day_index=day_index,
            stops=route_stops,
            legs=legs,
            totals=_totals_out(totals_for(straight_total)),
        )

    # ------------------------------------------------------------------ optimize

    async def optimize(self, trip_id: uuid.UUID, body: OptimizeRequest) -> OptimizeResponse:
        access = await require_access(self.db, trip_id, self.user.id, Need.EDIT)
        _check_day(access.trip, body.day_index)
        stops = await self._stops(trip_id, body.day_index)

        start = 0
        if body.start_stop_id is not None:
            start = -1
            for index in range(len(stops)):
                if stops[index].id == body.start_stop_id:
                    start = index
            if start == -1:
                raise StartStopNotFoundError("startStopId isn't one of the stops being optimized.")

        points = [_point(stop) for stop in stops]
        order = optimize_order(points, start)
        proposed = [stops[index] for index in order]

        before = totals_for(_straight_length(stops))
        after = totals_for(path_length(order, distance_matrix(points)) if points else 0.0)

        operations = []
        moves = new_keys([(stop.id, stop.sort_key) for stop in proposed])
        for stop in proposed:  # in the new order: the app shows them top to bottom
            if stop.id in moves:
                operations.append(MoveStopProposal(stop_id=stop.id, sort_key=moves[stop.id]))

        return OptimizeResponse(
            trip_id=trip_id,
            day_index=body.day_index,
            order=[stop.id for stop in proposed],
            before=_totals_out(before),
            after=_totals_out(after),
            saved_m=max(0, _metres(before.walking_m) - _metres(after.walking_m)),
            operations=operations,
        )

    # ------------------------------------------------------------------ split into days

    async def split_days(self, trip_id: uuid.UUID) -> SplitDaysResponse:
        """
        Every live stop gets a day (route first, cluster second); the
        trip's order becomes day 1's walk, then day 2's, and so on. The
        walk starts from the stop that is first now (often the hotel, or
        the traveller's own first pick).
        """
        access = await require_access(self.db, trip_id, self.user.id, Need.EDIT)
        trip = access.trip
        if trip.start_date is None:
            raise TripHasNoDatesError("Give the trip dates first: split-days spreads the stops over them.")
        days = day_count(trip.start_date, trip.end_date)
        stops = await self._stops(trip_id, None)

        pieces = split_into_days([_point(stop) for stop in stops], days)

        proposed_days = []
        day_operations = []
        new_order = []
        for day_number in range(1, days + 1):
            day_stops = [stops[index] for index in pieces[day_number - 1]]
            for stop in day_stops:
                new_order.append(stop)
                if stop.day_index != day_number:
                    day_operations.append(SetStopDayProposal(stop_id=stop.id, day_index=day_number))
            proposed_days.append(
                ProposedDay(
                    day_index=day_number,
                    stop_ids=[stop.id for stop in day_stops],
                    totals=_totals_out(totals_for(_straight_length(day_stops))),
                )
            )

        move_operations = []
        moves = new_keys([(stop.id, stop.sort_key) for stop in new_order])
        for stop in new_order:
            if stop.id in moves:
                move_operations.append(MoveStopProposal(stop_id=stop.id, sort_key=moves[stop.id]))

        return SplitDaysResponse(
            trip_id=trip_id,
            day_count=days,
            days=proposed_days,
            operations=day_operations + move_operations,
        )
