"""
SyncPullService: GET /me/sync/pull?cursor=&limit=, everything that changed since the cursor.

    a new phone:   GET /me/sync/pull                 -> page 1 of everything, cursor "8812.40", hasMore
                   GET /me/sync/pull?cursor=8812.40  -> the rest, cursor "8815.0", hasMore false
    later:         GET /me/sync/pull?cursor=8815.0   -> only what changed since

THE CURSOR is (txid, id) of the last change_log row the phone has seen,
written "txid.id". Why a transaction id, and why rows are only returned
when txid < xmin: read app/models/sync.py first. In short: rows become
visible in COMMIT order, not in the order their ids were handed out;
holding back every transaction that might still be running is what makes
"nothing can appear behind my cursor" true.

ONE SNAPSHOT: REPEATABLE READ, READ ONLY. xmin, the trip list, the log
rows and the current rows all come from the same moment.

WHAT A PAGE CONTAINS
  1. Log rows after the cursor and below xmin, oldest first, from the two
     scopes this traveller can see: their own (saved places) and their
     trips' (trips, stops). Each scope uses its own index; the two are
     merged in Python (like Momentum's 8 tables).
  2. One CHANGE per changed row, even if the row changed 5 times in the
     page: the phone needs the row as it is NOW, not its history. Each
     change sits where the row FIRST appears, so a trip comes before the
     stops that were added to it.
  3. The row as it is now: the record, or `deleted: true` (a tombstone, or
     a stop whose trip was deleted).

THE NEXT CURSOR
  - more to come: the last log row in the page (pull again at once);
  - nothing more: (xmin, 0). Every transaction below xmin has finished and
    everything it wrote was just delivered, so the next pull can start at xmin.

A FIRST PULL (no cursor) reads the log from the beginning: one code path
for "new phone" and "catching up". Tombstones are included: a phone deletes
a row it never had, which is a no-op, and the app stays simple.

PHASE 4: SHARED TRIPS
  - THE TRIP SCOPE is now "every trip I'm a member of" (my live
    trip_members rows), not "every trip I own". Sara's phone pulls Ali's
    edits to their shared trip exactly like her own.
  - MEMBER changes: the trip's member list ("<tripId>:<userId>").
  - TRIP_ACCESS rows (user scope: MY access to a trip changed) never reach
    the phone as themselves:
      * I'm in the trip now (I just joined, or my role changed): the WHOLE
        trip, as it is now: the trip, its live stops and its members. My
        cursor is already past the trip's history (it happened before I
        joined), so replaying the log could never deliver it;
      * I'm not in it any more (removed, left): the trip's removal,
        `deleted: true`. The phone drops the trip with its stops and members.
  - A trip I'm not in reads as deleted, whatever the log says: the same
    rule for "removed", "left" and "never was a member".
  The membership list is read in the SAME snapshot as the log, so "who is
  in which trip" and "what changed" can't disagree.

409 SYNC_RESET_REQUIRED: a cursor this server could never have given out
(a txid beyond the newest transaction, e.g. after restoring an older
backup). The phone must drop its sync state and pull from the start.
"""

import re
import uuid
from dataclasses import dataclass

from fastapi.exceptions import RequestValidationError
from sqlalchemy import select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError
from app.models import ChangeEntity, ChangeLog, SavedPlace, Trip, TripMember, TripRole, TripStop, User
from app.schemas.sync import Change, PullResponse
from app.services.trip_service import (
    live_members_in_order,
    member_key,
    to_member_record,
    to_saved_place_record,
    to_stop_record,
    to_trip_record,
)

CURSOR_PATTERN = re.compile(r"^(\d{1,19})\.(\d{1,19})$")


class SyncResetRequiredError(ConflictError):
    code = "SYNC_RESET_REQUIRED"


@dataclass(frozen=True, order=True)
class Cursor:
    txid: int
    log_id: int

    def encode(self) -> str:
        return f"{self.txid}.{self.log_id}"


START = Cursor(0, 0)


def parse_cursor(raw: str | None) -> Cursor:
    if raw is None:
        return START
    match = CURSOR_PATTERN.match(raw)
    if match is None:
        raise RequestValidationError(
            [{"loc": ("query", "cursor"), "msg": "Not a cursor this server gave out.", "type": "value_error"}]
        )
    return Cursor(int(match.group(1)), int(match.group(2)))


class SyncPullService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user

    async def pull(self, raw_cursor: str | None, limit: int) -> PullResponse:
        cursor = parse_cursor(raw_cursor)

        # End the transaction the login check opened (READ COMMITTED), then
        # start a REPEATABLE READ one: SET TRANSACTION must be its first statement.
        await self.db.commit()
        await self.db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))

        snapshot = (
            await self.db.execute(
                text(
                    "SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint AS xmin, "
                    "pg_snapshot_xmax(pg_current_snapshot())::text::bigint AS xmax"
                )
            )
        ).one()
        if cursor.txid > snapshot.xmax:
            raise SyncResetRequiredError(
                "This cursor is ahead of the server (restored from a backup?). Drop the local sync state and pull from the start."
            )

        # Every trip I'm in right now (deleted ones too: their tombstones
        # must reach me), with my role in it.
        my_roles: dict[uuid.UUID, TripRole] = {}
        statement = select(TripMember.trip_id, TripMember.role).where(
            TripMember.user_id == self.user.id, TripMember.removed_at.is_(None)
        )
        for trip_id, role in (await self.db.execute(statement)).all():
            my_roles[trip_id] = role

        log_rows = await self._log_rows(ChangeLog.user_id == self.user.id, cursor, snapshot.xmin, limit)
        if my_roles:
            trip_scope = ChangeLog.trip_id.in_(list(my_roles))
            log_rows.extend(await self._log_rows(trip_scope, cursor, snapshot.xmin, limit))
        log_rows.sort(key=lambda row: (row.txid, row.id))

        page = log_rows[:limit]
        has_more = len(log_rows) > limit
        changes = await self._changes_for(page, my_roles)

        if has_more:
            next_cursor = Cursor(page[-1].txid, page[-1].id)
        else:
            next_cursor = max(cursor, Cursor(snapshot.xmin, 0))

        await self.db.rollback()  # read-only: ends the snapshot
        return PullResponse(changes=changes, cursor=next_cursor.encode(), has_more=has_more)

    async def _log_rows(self, scope, cursor: Cursor, xmin: int, limit: int) -> list[ChangeLog]:
        """One scope's log rows after the cursor, from finished transactions only. limit + 1: is there more?"""
        statement = (
            select(ChangeLog)
            .where(
                scope,
                tuple_(ChangeLog.txid, ChangeLog.id) > tuple_(cursor.txid, cursor.log_id),
                ChangeLog.txid < xmin,
            )
            .order_by(ChangeLog.txid, ChangeLog.id)
            .limit(limit + 1)
        )
        return list((await self.db.scalars(statement)).all())

    async def _changes_for(self, page: list[ChangeLog], my_roles: dict[uuid.UUID, TripRole]) -> list[Change]:
        # 1. Each changed row once, in the order it first appears. TRIP_ACCESS
        #    keys stay in the list for now: step 2 replaces them.
        seen: set[tuple[ChangeEntity, str]] = set()
        ordered: list[tuple[ChangeEntity, str]] = []
        for row in page:
            key = (row.entity, row.entity_key)
            if key not in seen:
                seen.add(key)
                ordered.append(key)

        # 2. TRIP_ACCESS -> the whole trip (I'm in it) or its removal (I'm not).
        joined_trips = []
        for entity, key in ordered:
            if entity == ChangeEntity.TRIP_ACCESS and uuid.UUID(key) in my_roles:
                joined_trips.append(uuid.UUID(key))
        stops_by_id: dict[str, TripStop] = {}
        members_by_key: dict[str, tuple[TripMember, str]] = {}
        stops_of_trip: dict[str, list[str]] = {}
        members_of_trip: dict[str, list[str]] = {}
        if joined_trips:
            for trip_id in joined_trips:
                stops_of_trip[str(trip_id)] = []
                members_of_trip[str(trip_id)] = []
            stops_statement = (
                select(TripStop)
                .where(TripStop.trip_id.in_(joined_trips), TripStop.deleted_at.is_(None))
                .order_by(TripStop.trip_id, TripStop.sort_key, TripStop.id)
            )
            for stop in (await self.db.scalars(stops_statement)).all():
                stops_by_id[str(stop.id)] = stop
                stops_of_trip[str(stop.trip_id)].append(str(stop.id))
            for member, name in (await self.db.execute(live_members_in_order(joined_trips))).all():
                key = member_key(member.trip_id, member.user_id)
                members_by_key[key] = (member, name)
                members_of_trip[str(member.trip_id)].append(key)

        expanded: list[tuple[ChangeEntity, str]] = []
        emitted: set[tuple[ChangeEntity, str]] = set()

        def emit(entity: ChangeEntity, key: str) -> None:
            if (entity, key) not in emitted:
                emitted.add((entity, key))
                expanded.append((entity, key))

        for entity, key in ordered:
            if entity != ChangeEntity.TRIP_ACCESS:
                emit(entity, key)
                continue
            emit(ChangeEntity.TRIP, key)  # a record, or deleted (I'm not in it): step 4 decides
            for stop_id in stops_of_trip.get(key, []):
                emit(ChangeEntity.STOP, stop_id)
            for one_member in members_of_trip.get(key, []):
                emit(ChangeEntity.MEMBER, one_member)

        # 3. The rows as they are now: one query per kind (never one per row).
        place_ids = []
        stop_ids = []
        wanted_members = []
        trip_ids: set[uuid.UUID] = set()
        for entity, key in expanded:
            if entity == ChangeEntity.SAVED_PLACE:
                place_ids.append(key)
            elif entity == ChangeEntity.TRIP:
                trip_ids.add(uuid.UUID(key))
            elif entity == ChangeEntity.STOP and key not in stops_by_id:
                stop_ids.append(uuid.UUID(key))
            elif entity == ChangeEntity.MEMBER and key not in members_by_key:
                trip_part, user_part = key.split(":")
                wanted_members.append((uuid.UUID(trip_part), uuid.UUID(user_part)))

        saved_by_place = {}
        if place_ids:
            statement = select(SavedPlace).where(SavedPlace.user_id == self.user.id, SavedPlace.place_id.in_(place_ids))
            for saved in (await self.db.scalars(statement)).all():
                saved_by_place[saved.place_id] = saved
        if stop_ids:
            for stop in (await self.db.scalars(select(TripStop).where(TripStop.id.in_(stop_ids)))).all():
                stops_by_id[str(stop.id)] = stop
        if wanted_members:
            statement = (
                select(TripMember, User.name)
                .join(User, User.id == TripMember.user_id)
                .where(tuple_(TripMember.trip_id, TripMember.user_id).in_(wanted_members))
            )
            for member, name in (await self.db.execute(statement)).all():
                members_by_key[member_key(member.trip_id, member.user_id)] = (member, name)

        # The trips everything above belongs to: is it live, and am I in it?
        for stop in stops_by_id.values():
            trip_ids.add(stop.trip_id)
        for member, _ in members_by_key.values():
            trip_ids.add(member.trip_id)
        trips_by_id: dict[uuid.UUID, Trip] = {}
        if trip_ids:
            for trip in (await self.db.scalars(select(Trip).where(Trip.id.in_(list(trip_ids))))).all():
                trips_by_id[trip.id] = trip

        def trip_is_mine_and_live(trip_id: uuid.UUID) -> bool:
            trip = trips_by_id.get(trip_id)
            return trip is not None and trip.deleted_at is None and trip_id in my_roles

        # 4. A record, or a tombstone.
        changes = []
        for entity, key in expanded:
            record = None
            if entity == ChangeEntity.SAVED_PLACE:
                saved = saved_by_place.get(key)
                if saved is not None and saved.deleted_at is None:
                    record = to_saved_place_record(saved)
            elif entity == ChangeEntity.TRIP:
                trip_id = uuid.UUID(key)
                if trip_is_mine_and_live(trip_id):
                    record = to_trip_record(trips_by_id[trip_id], my_roles[trip_id])
            elif entity == ChangeEntity.STOP:
                stop = stops_by_id.get(key)
                if stop is not None and stop.deleted_at is None and trip_is_mine_and_live(stop.trip_id):
                    record = to_stop_record(stop)
            else:
                found = members_by_key.get(key)
                if found is not None:
                    member, name = found
                    if member.removed_at is None and trip_is_mine_and_live(member.trip_id):
                        record = to_member_record(member, name)
            changes.append(Change(entity=entity.value, id=key, deleted=record is None, record=record))
        return changes
