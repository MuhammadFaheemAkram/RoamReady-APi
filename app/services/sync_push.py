"""
SyncPushService: POST /me/sync/push, apply what a phone did offline.

    for each operation, IN ORDER:
        1. claim its opId         (pushed before? -> the stored answer, nothing applied again)
        2. apply it, in a SAVEPOINT
             ok        -> APPLIED
             a rule    -> REJECTED + a reason; the savepoint rolls back ONLY this operation
        3. store the outcome with the opId
    COMMIT once, at the end

ONE TRANSACTION FOR THE WHOLE PUSH. Every row it changes becomes visible
to other phones at the same moment, and every change_log row it writes
carries the same transaction id, so a pull gets "the trip AND its stops"
together, never half of a push (app/models/sync.py).

SAVEPOINTS: a rejected operation must not undo the ones before it. A
SAVEPOINT is a bookmark inside the transaction: ROLLBACK TO SAVEPOINT
undoes only what happened after it. SQLAlchemy: `async with
db.begin_nested():` (rolled back automatically when the block raises).

IDEMPOTENCY (safe to retry): the phone sent the push, the tunnel ate the
answer, the phone sends it again. Each operation's opId is claimed with
`INSERT ... ON CONFLICT DO NOTHING`:
  - claimed: apply it;
  - already there: return the stored outcome; nothing is applied twice.
Two copies of the SAME push arriving at the same time: the second INSERT
waits for the first transaction, then sees the conflict (tested).

LOCK THE PARENT. Every operation on a stop first locks its TRIP row
(SELECT ... FOR UPDATE). So all changes to one trip happen one at a time:
two phones adding "the 100th stop" can't both get in, and a stop can't be
added to a trip that is being deleted at that very moment. Different trips
never wait for each other.

WHAT EACH OPERATION DOES (and when it's "already done", it's APPLIED: the
traveller wanted that state, and it is that state)

    SAVE_PLACE        copy the catalog place; saved again after an unsave = the same row back
    UNSAVE_PLACE      tombstone (not saved: nothing to do)
    CREATE_TRIP       the phone's id; the same trip again (a retry with a new opId) is fine
    RENAME_TRIP       new title (last push wins)
    DELETE_TRIP       tombstone; its stops go with it (already deleted: nothing to do)
    ADD_STOP          copy the place, with the phone's sort key; same city; once per trip
    MOVE_STOP         new sort key (last push wins)
    SET_STOP_VISITED  ticked / unticked (last push wins)
    REMOVE_STOP       tombstone (already removed: nothing to do)
    SET_TRIP_DATES    Phase 5: new dates (or none); stops past the new last day become "not scheduled"
    SET_STOP_DAY      Phase 5: which day (or none); the trip needs dates, the day must be in the trip
    SET_STOP_NOTE     Phase 5: the note ("" or null removes it)

A DELETED TRIP OR STOP REJECTS later edits (TRIP_NOT_FOUND /
STOP_NOT_FOUND): deleting wins. The phone drops its pending operation, and
its next pull removes the row.

PHASE 4: SHARED TRIPS
  - WHO MAY: every trip operation asks app/services/trip_access.py.
    Editing (rename, stops) needs OWNER or EDITOR; DELETE_TRIP needs OWNER.
    Not a member -> TRIP_NOT_FOUND / STOP_NOT_FOUND (a stranger learns
    nothing); a viewer editing, or an editor deleting -> INSUFFICIENT_ROLE.
  - CREATE_TRIP also writes the creator's OWNER membership row.
  - HISTORY: every operation that really changed a trip writes one
    trip_activity row ("Ali added Belém Tower"), inside the same savepoint:
    a rejected operation leaves no history line. "Already the wanted state"
    (a retry, ticking a ticked stop) writes none either.
  - PUSH: after the COMMIT, the other members of the trips this push
    changed get ONE coalesced notification per trip per 5 minutes
    (app/services/trip_notify.py). After the commit, never before: a push
    about a change that then rolled back would be a lie.
  - CONFLICTS between two people are the same as between two phones of one
    person: each operation touches one field; the trip lock puts them in
    one order; the later one wins that field; delete wins over edits.
    tests/test_shared_trips_concurrency.py runs two editors who were offline.

PHASE 5: TRIP PLANNING
  - SET_TRIP_DATES that SHORTENS the trip (or removes the dates) also
    clears day_index on the stops past the new last day: "day 5" of a
    3-day trip would be nonsense. The server changes those stops itself,
    and the change_log trigger logs each one, so every phone pulls them:
    a change the SERVER derives syncs exactly like one a phone pushed.
    Moving the trip (same length, other dates) keeps every stop's day.
  - SET_STOP_VISITED may carry `visitedAt`, the phone's time of the tick:
    offline-first means "when it happened" and "when the server heard"
    can be hours apart. A time in the future (a phone with a wrong clock)
    is taken as now.
  - /optimize and /split-days change NOTHING here: they answer with
    MOVE_STOP / SET_STOP_DAY operations that the app pushes like any other
    (app/services/planning_service.py).
"""

import hashlib
import json
import uuid
from dataclasses import dataclass, field

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.domain.fractional_index import REBALANCE_LENGTH, keys_for
from app.domain.trip_days import MAX_TRIP_DAYS, day_count
from app.models import (
    ActivityKind,
    CatalogStatus,
    City,
    OperationStatus,
    Place,
    SavedPlace,
    SyncOperation,
    Trip,
    TripActivity,
    TripMember,
    TripRole,
    TripStop,
    User,
)
from app.schemas.sync import (
    AddStopOp,
    CreateTripOp,
    DeleteTripOp,
    MoveStopOp,
    Operation,
    PushResponse,
    PushResult,
    RemoveStopOp,
    RenameTripOp,
    SavePlaceOp,
    SetStopDayOp,
    SetStopNoteOp,
    SetStopVisitedOp,
    SetTripDatesOp,
    UnsavePlaceOp,
)
from app.services.trip_access import Need, RoleTooLow, TripNotFound, check_access
from app.services.trip_notify import schedule_trip_push
from app.services.trip_service import live_stops_in_order

MAX_LIVE_TRIPS = 200
MAX_STOPS_PER_TRIP = 100
MAX_SAVED_PLACES = 1_000


class Rejected(Exception):
    """A rule said no to ONE operation. `reason` is the code the app switches on."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass
class CatalogPlace:
    place: Place
    city_name: str


@dataclass
class Activity:
    """A history line an operation wants written: trip, kind, and what the sentence needs."""

    trip_id: uuid.UUID
    kind: ActivityKind
    data: dict = field(default_factory=dict)


def payload_hash(operation: Operation) -> str:
    """
    SHA-256 of the operation as JSON with sorted keys: the same operation always hashes the same.

    exclude_none (Phase 5): SET_STOP_VISITED gained an OPTIONAL field. With
    nulls included, an operation stored before the upgrade (hashed without
    "visitedAt") and its retry after it (hashed with "visitedAt": null)
    would no longer match, and the retry would be refused as OP_ID_REUSED.
    Leaving nulls out hashes old operations exactly as before.
    """
    data = operation.model_dump(mode="json", by_alias=True, exclude_none=True)
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class SyncPushService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user
        # The trips this push really changed (for the collaborator push).
        self.changed_trips: set[uuid.UUID] = set()

    async def push(self, operations: list[Operation]) -> PushResponse:
        results = []
        for operation in operations:
            results.append(await self._run_one(operation))
        await self.db.commit()
        if self.changed_trips:
            await schedule_trip_push(self.db, self.changed_trips, self.user.id)
        return PushResponse(results=results)

    # ------------------------------------------------------------ one operation

    async def _run_one(self, operation: Operation) -> PushResult:
        hashed = payload_hash(operation)
        claim = (
            insert(SyncOperation)
            .values(
                user_id=self.user.id,
                op_id=operation.op_id,
                type=operation.type,
                payload_hash=hashed,
                status=OperationStatus.APPLIED,  # a placeholder until we know
            )
            .on_conflict_do_nothing(index_elements=["user_id", "op_id"])
            .returning(SyncOperation.op_id)
        )
        claimed = await self.db.scalar(claim)
        if claimed is None:
            return await self._stored_result(operation, hashed)

        status = OperationStatus.APPLIED
        reason = None
        message = None
        try:
            async with self.db.begin_nested():
                activity = await self._apply(operation)
                if activity is not None:
                    await self._record(activity)
            if activity is not None:
                self.changed_trips.add(activity.trip_id)
        except Rejected as rejection:
            status = OperationStatus.REJECTED
            reason = rejection.reason
            message = rejection.message
        except IntegrityError as error:
            # The safety net under the checks in _apply: a constraint the
            # checks didn't foresee. Still only THIS operation is refused.
            status = OperationStatus.REJECTED
            reason = "CONFLICT"
            message = f"The database refused this change ({_constraint_name(error)})."

        await self.db.execute(
            update(SyncOperation)
            .where(SyncOperation.user_id == self.user.id, SyncOperation.op_id == operation.op_id)
            .values(status=status, reason=reason, message=message)
        )
        return PushResult(op_id=operation.op_id, status=status, reason=reason, message=message)

    async def _stored_result(self, operation: Operation, hashed: str) -> PushResult:
        stored = await self.db.scalar(
            select(SyncOperation).where(SyncOperation.user_id == self.user.id, SyncOperation.op_id == operation.op_id)
        )
        if stored.payload_hash != hashed:
            return PushResult(
                op_id=operation.op_id,
                status=OperationStatus.REJECTED,
                reason="OP_ID_REUSED",
                message="This opId was already used for a different operation. Generate a new UUID per operation.",
            )
        return PushResult(op_id=stored.op_id, status=stored.status, reason=stored.reason, message=stored.message)

    async def _apply(self, operation: Operation) -> Activity | None:
        """
        A plain if/elif chain: easy to read, and each branch is one method.
        Returns the history line to write, or None (saved places have no
        trip history; "already the wanted state" changed nothing).
        """
        activity = None
        if isinstance(operation, SavePlaceOp):
            await self._save_place(operation)
        elif isinstance(operation, UnsavePlaceOp):
            await self._unsave_place(operation)
        elif isinstance(operation, CreateTripOp):
            activity = await self._create_trip(operation)
        elif isinstance(operation, RenameTripOp):
            trip = await self._lock_live_trip(operation.trip_id)
            if trip.title != operation.title:
                trip.title = operation.title
                activity = Activity(trip.id, ActivityKind.TRIP_RENAMED, {"title": operation.title})
        elif isinstance(operation, DeleteTripOp):
            activity = await self._delete_trip(operation)
        elif isinstance(operation, AddStopOp):
            activity = await self._add_stop(operation)
        elif isinstance(operation, MoveStopOp):
            stop = await self._lock_live_stop(operation.stop_id)
            if stop.sort_key != operation.sort_key:
                stop.sort_key = operation.sort_key
                await self._rebalance_if_needed(stop.trip_id, operation.sort_key)
                activity = Activity(stop.trip_id, ActivityKind.STOP_MOVED, _stop_data(stop))
        elif isinstance(operation, SetStopVisitedOp):
            stop = await self._lock_live_stop(operation.stop_id)
            if stop.visited != operation.visited:
                stop.visited = operation.visited
                stop.visited_at = _visited_at(operation) if operation.visited else None
                kind = ActivityKind.STOP_VISITED if operation.visited else ActivityKind.STOP_UNVISITED
                activity = Activity(stop.trip_id, kind, _stop_data(stop))
        elif isinstance(operation, RemoveStopOp):
            activity = await self._remove_stop(operation)
        elif isinstance(operation, SetTripDatesOp):
            activity = await self._set_trip_dates(operation)
        elif isinstance(operation, SetStopDayOp):
            activity = await self._set_stop_day(operation)
        elif isinstance(operation, SetStopNoteOp):
            stop = await self._lock_live_stop(operation.stop_id)
            note = operation.note or None  # "" (after trimming) = no note
            if stop.note != note:
                stop.note = note
                activity = Activity(stop.trip_id, ActivityKind.STOP_NOTE_CHANGED, {**_stop_data(stop), "removed": note is None})
        # Send the UPDATEs now, inside the savepoint, so a constraint error
        # is caught as THIS operation's failure.
        await self.db.flush()
        return activity

    async def _record(self, activity: Activity) -> None:
        self.db.add(
            TripActivity(
                trip_id=activity.trip_id,
                actor_id=self.user.id,
                kind=activity.kind,
                data=activity.data,
                created_at=clock.utc_now(),
            )
        )
        await self.db.flush()

    # ------------------------------------------------------------ saved places

    async def _catalog_place(self, place_id: str) -> CatalogPlace:
        """An ACTIVE place in an ACTIVE city, or PLACE_NOT_FOUND."""
        row = (
            await self.db.execute(
                select(Place, City.name)
                .join(City, City.id == Place.city_id)
                .where(
                    Place.id == place_id,
                    Place.status == CatalogStatus.ACTIVE,
                    City.status == CatalogStatus.ACTIVE,
                )
            )
        ).first()
        if row is None:
            raise Rejected("PLACE_NOT_FOUND", f"No place {place_id!r} in the catalog (or it was retired).")
        return CatalogPlace(place=row[0], city_name=row[1])

    async def _save_place(self, operation: SavePlaceOp) -> None:
        catalog = await self._catalog_place(operation.place_id)
        saved = await self.db.get(SavedPlace, (self.user.id, operation.place_id), with_for_update=True)
        if saved is not None and saved.deleted_at is None:
            return  # already saved: the wanted state

        live_count = await self.db.scalar(
            select(func.count())
            .select_from(SavedPlace)
            .where(SavedPlace.user_id == self.user.id, SavedPlace.deleted_at.is_(None))
        )
        if live_count >= MAX_SAVED_PLACES:
            raise Rejected("TOO_MANY_SAVED_PLACES", f"You can save up to {MAX_SAVED_PLACES} places.")

        if saved is None:
            saved = SavedPlace(user_id=self.user.id, place_id=operation.place_id)
            self.db.add(saved)
        # A fresh snapshot (the catalog may have changed since the last save).
        _copy_snapshot(saved, catalog.place)
        saved.city_name = catalog.city_name
        saved.saved_at = clock.utc_now()
        saved.deleted_at = None

    async def _unsave_place(self, operation: UnsavePlaceOp) -> None:
        saved = await self.db.get(SavedPlace, (self.user.id, operation.place_id), with_for_update=True)
        if saved is None or saved.deleted_at is not None:
            return  # not saved: the wanted state
        saved.deleted_at = clock.utc_now()

    # ------------------------------------------------------------------ trips

    async def _create_trip(self, operation: CreateTripOp) -> Activity | None:
        existing = await self.db.get(Trip, operation.trip_id)
        if existing is not None:
            same_trip = existing.owner_id == self.user.id and existing.city_id == operation.city_id
            if same_trip and existing.deleted_at is None:
                return None  # this trip exists already (a retry with a new opId)
            raise Rejected("TRIP_ID_TAKEN", "That trip id is already used. Generate a new UUID.")

        city = await self.db.scalar(
            select(City.id).where(City.id == operation.city_id, City.status == CatalogStatus.ACTIVE)
        )
        if city is None:
            raise Rejected("CITY_NOT_FOUND", f"No city {operation.city_id!r} in the catalog.")

        live_trips = await self.db.scalar(
            select(func.count()).select_from(Trip).where(Trip.owner_id == self.user.id, Trip.deleted_at.is_(None))
        )
        if live_trips >= MAX_LIVE_TRIPS:
            raise Rejected("TOO_MANY_TRIPS", f"You can have up to {MAX_LIVE_TRIPS} trips. Delete an old one first.")

        self.db.add(Trip(id=operation.trip_id, owner_id=self.user.id, city_id=operation.city_id, title=operation.title))
        # The trip row first (the member row points at it), then its owner's membership.
        await self.db.flush()
        self.db.add(
            TripMember(trip_id=operation.trip_id, user_id=self.user.id, role=TripRole.OWNER, joined_at=clock.utc_now())
        )
        return Activity(operation.trip_id, ActivityKind.TRIP_CREATED, {"title": operation.title})

    async def _access(self, trip_id: uuid.UUID, need: Need, allow_deleted: bool = False):
        """
        TripAccess with the trip row LOCKED (SELECT ... FOR UPDATE) until
        COMMIT: every change to this trip (its stops, its members) happens
        one at a time. Its two "no"s become this operation's rejection.
        """
        try:
            return await check_access(self.db, trip_id, self.user.id, need, lock=True, allow_deleted=allow_deleted)
        except TripNotFound:
            raise Rejected("TRIP_NOT_FOUND", "No such trip (or it was deleted, or you're not in it).")
        except RoleTooLow as error:
            raise Rejected("INSUFFICIENT_ROLE", error.message)

    async def _lock_live_trip(self, trip_id: uuid.UUID) -> Trip:
        """A live trip this traveller may EDIT, locked. Otherwise TRIP_NOT_FOUND or INSUFFICIENT_ROLE."""
        access = await self._access(trip_id, Need.EDIT)
        return access.trip

    async def _delete_trip(self, operation: DeleteTripOp) -> Activity | None:
        """Only the OWNER. Already deleted: the wanted state (for members; strangers get TRIP_NOT_FOUND)."""
        access = await self._access(operation.trip_id, Need.MANAGE, allow_deleted=True)
        trip = access.trip
        if trip.deleted_at is not None:
            return None
        trip.deleted_at = clock.utc_now()
        # The stops (and members) stay as they are: a deleted trip's stops are
        # deleted with it as far as any reader is concerned (the pull reports
        # them deleted), and every member's phone gets the trip's tombstone.
        return Activity(trip.id, ActivityKind.TRIP_DELETED, {"title": trip.title})

    # ------------------------------------------------------------------ stops

    async def _add_stop(self, operation: AddStopOp) -> Activity | None:
        trip = await self._lock_live_trip(operation.trip_id)

        existing = await self.db.get(TripStop, operation.stop_id)
        if existing is not None:
            if existing.trip_id == trip.id and existing.place_id == operation.place_id and existing.deleted_at is None:
                return None  # this stop exists already (a retry with a new opId)
            raise Rejected("STOP_ID_TAKEN", "That stop id is already used. Generate a new UUID.")

        catalog = await self._catalog_place(operation.place_id)
        if catalog.place.city_id != trip.city_id:
            raise Rejected(
                "PLACE_IN_OTHER_CITY", f"{catalog.place.name} is in {catalog.city_name}, not in this trip's city."
            )

        live_stops = 0
        for stop in (await self.db.scalars(live_stops_in_order(trip.id))).all():
            live_stops = live_stops + 1
            if stop.place_id == operation.place_id:
                raise Rejected("DUPLICATE_PLACE", f"{catalog.place.name} is already in this trip.")
        if live_stops >= MAX_STOPS_PER_TRIP:
            raise Rejected("TRIP_FULL", f"A trip can have up to {MAX_STOPS_PER_TRIP} stops.")

        stop = TripStop(
            id=operation.stop_id,
            trip_id=trip.id,
            sort_key=operation.sort_key,
            visited=False,
            added_by_id=self.user.id,
        )
        _copy_snapshot(stop, catalog.place)
        self.db.add(stop)
        await self.db.flush()
        await self._rebalance_if_needed(trip.id, operation.sort_key)
        return Activity(trip.id, ActivityKind.STOP_ADDED, _stop_data(stop))

    async def _lock_live_stop(self, stop_id: uuid.UUID) -> TripStop:
        stop, _ = await self._lock_live_stop_and_trip(stop_id)
        return stop

    async def _lock_live_stop_and_trip(self, stop_id: uuid.UUID) -> tuple[TripStop, Trip]:
        """Find the stop, lock ITS TRIP (the parent) with an EDIT check, then check the stop is live."""
        trip_id = await self.db.scalar(select(TripStop.trip_id).where(TripStop.id == stop_id))
        if trip_id is None:
            raise Rejected("STOP_NOT_FOUND", "No such stop.")
        try:
            trip = await self._lock_live_trip(trip_id)
        except Rejected as rejection:
            if rejection.reason == "TRIP_NOT_FOUND":
                raise Rejected("STOP_NOT_FOUND", "No such stop (or its trip was deleted).")
            raise  # INSUFFICIENT_ROLE: a viewer can see the stop, so say why
        stop = await self.db.get(TripStop, stop_id, populate_existing=True)
        if stop.deleted_at is not None:
            raise Rejected("STOP_NOT_FOUND", "That stop was removed.")
        return stop, trip

    async def _remove_stop(self, operation: RemoveStopOp) -> Activity | None:
        trip_id = await self.db.scalar(select(TripStop.trip_id).where(TripStop.id == operation.stop_id))
        if trip_id is None:
            raise Rejected("STOP_NOT_FOUND", "No such stop.")
        try:
            access = await self._access(trip_id, Need.EDIT, allow_deleted=True)
        except Rejected as rejection:
            if rejection.reason == "TRIP_NOT_FOUND":
                raise Rejected("STOP_NOT_FOUND", "No such stop.")
            raise
        stop = await self.db.get(TripStop, operation.stop_id, populate_existing=True)
        if stop.deleted_at is not None or access.trip.deleted_at is not None:
            return None  # already removed, or the whole trip is deleted: the wanted state
        stop.deleted_at = clock.utc_now()
        return Activity(trip_id, ActivityKind.STOP_REMOVED, _stop_data(stop))

    # ------------------------------------------------------------ planning (Phase 5)

    async def _set_trip_dates(self, operation: SetTripDatesOp) -> Activity | None:
        trip = await self._lock_live_trip(operation.trip_id)
        if trip.start_date == operation.start_date and trip.end_date == operation.end_date:
            return None  # already these dates

        days = 0
        if operation.start_date is not None:
            days = day_count(operation.start_date, operation.end_date)
            if days > MAX_TRIP_DAYS:
                raise Rejected("TRIP_TOO_LONG", f"A trip can be up to {MAX_TRIP_DAYS} days long.")
        trip.start_date = operation.start_date
        trip.end_date = operation.end_date

        # Stops scheduled past the new last day go back to "not scheduled"
        # (all of them, when the dates are removed: days = 0).
        unscheduled = 0
        for stop in (await self.db.scalars(live_stops_in_order(trip.id))).all():
            if stop.day_index is not None and stop.day_index > days:
                stop.day_index = None
                unscheduled = unscheduled + 1

        data = {"unscheduledStops": unscheduled}
        if operation.start_date is not None:
            data["startDate"] = operation.start_date.isoformat()
            data["endDate"] = operation.end_date.isoformat()
        return Activity(trip.id, ActivityKind.TRIP_DATES_CHANGED, data)

    async def _set_stop_day(self, operation: SetStopDayOp) -> Activity | None:
        stop, trip = await self._lock_live_stop_and_trip(operation.stop_id)
        if stop.day_index == operation.day_index:
            return None  # already on that day
        if operation.day_index is not None:
            if trip.start_date is None:
                raise Rejected("TRIP_HAS_NO_DATES", "Give the trip dates before planning its days.")
            days = day_count(trip.start_date, trip.end_date)
            if operation.day_index > days:
                raise Rejected("DAY_OUT_OF_RANGE", f"This trip has {days} day(s); there is no day {operation.day_index}.")
        stop.day_index = operation.day_index
        return Activity(trip.id, ActivityKind.STOP_SCHEDULED, {**_stop_data(stop), "dayIndex": operation.day_index})

    async def _rebalance_if_needed(self, trip_id: uuid.UUID, new_key: str) -> None:
        """
        Keys grow when stops keep landing in the same gap (fractional_index.py).
        Past REBALANCE_LENGTH, give every live stop a fresh short key, in the
        current order. Each changed stop gets a change_log row (the trigger),
        so every phone pulls the new keys. Rare: it takes hundreds of moves
        into one spot.
        """
        if len(new_key) <= REBALANCE_LENGTH:
            return
        await self.db.flush()
        stops = (await self.db.scalars(live_stops_in_order(trip_id))).all()
        fresh_keys = keys_for(len(stops))
        for index in range(len(stops)):
            stops[index].sort_key = fresh_keys[index]


def _stop_data(stop: TripStop) -> dict:
    """What a stop's history line needs: its name (a snapshot) and its id."""
    return {"placeName": stop.name, "stopId": str(stop.id)}


def _visited_at(operation: SetStopVisitedOp):
    """The phone's time of the tick, but never in the future (a phone whose clock is wrong)."""
    now = clock.utc_now()
    if operation.visited_at is None or operation.visited_at > now:
        return now
    return operation.visited_at


def _copy_snapshot(target: SavedPlace | TripStop, place: Place) -> None:
    target.place_id = place.id
    target.city_id = place.city_id
    target.name = place.name
    target.description = place.description
    target.category = place.category
    target.image_url = place.image_url
    target.rating = place.rating
    target.latitude = place.latitude
    target.longitude = place.longitude


def _constraint_name(error: IntegrityError) -> str:
    cause = getattr(error.orig, "__cause__", None)
    return getattr(cause, "constraint_name", None) or "a constraint"
