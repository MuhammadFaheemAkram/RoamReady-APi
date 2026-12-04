"""
TripService: reading a traveller's own data (Phase 3), and the trips shared
with them (Phase 4).

    GET /me/saved-places         newest first
    GET /me/trips                every trip you're a member of, newest first,
                                 with stop counts, your role and the member count
    GET /me/trips/{tripId}       the trip, its stops in order, and its members

WRITES DON'T COME THROUGH HERE. Every change goes through ONE door, the
sync push (app/services/sync_push.py), whether the phone is online or has
been offline for a week. Two write paths would mean two sets of rules to
keep identical. An online app simply pushes at once.

Also here: the functions that turn rows into records, shared with the pull.

PHASE 5: the summaries and the detail also say where the trip stands
TODAY IN ITS CITY (status, dayCount, currentDay). That needs the city's
time zone, so both reads join the cities table.
"""

import uuid

from sqlalchemy import Integer, and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.domain.trip_days import city_today, day_count, day_index_on, trip_status
from app.models import City, SavedPlace, Trip, TripMember, TripRole, TripStop, User
from app.schemas.sync import (
    MemberRecord,
    SavedPlaceRecord,
    StopRecord,
    TripDetail,
    TripRecord,
    TripSummary,
    TripTiming,
)
from app.services.trip_access import Need, require_access


def to_saved_place_record(saved: SavedPlace) -> SavedPlaceRecord:
    return SavedPlaceRecord(
        place_id=saved.place_id,
        city_id=saved.city_id,
        city_name=saved.city_name,
        name=saved.name,
        description=saved.description,
        category=saved.category,
        image_url=saved.image_url,
        rating=saved.rating,
        latitude=saved.latitude,
        longitude=saved.longitude,
        saved_at=saved.saved_at,
    )


def to_trip_record(trip: Trip, role: TripRole) -> TripRecord:
    """`role` is the READER's role: the same trip reads OWNER for Sara and EDITOR for Ali."""
    return TripRecord(
        id=trip.id,
        city_id=trip.city_id,
        title=trip.title,
        owner_id=trip.owner_id,
        role=role,
        start_date=trip.start_date,
        end_date=trip.end_date,
        created_at=trip.created_at,
        updated_at=trip.updated_at,
    )


def to_member_record(member: TripMember, name: str) -> MemberRecord:
    return MemberRecord(
        trip_id=member.trip_id, user_id=member.user_id, name=name, role=member.role, joined_at=member.joined_at
    )


def member_key(trip_id, user_id) -> str:
    """A MEMBER change's id: the same text the database trigger writes (app/models/sharing.py)."""
    return f"{trip_id}:{user_id}"


def live_members_in_order(trip_ids: list[uuid.UUID]):
    """
    The statement for these trips' current members with their names: the
    owner first, then by joining date. Rows of (TripMember, name).
    """
    owner_first = case((TripMember.role == TripRole.OWNER, 0), else_=1)
    return (
        select(TripMember, User.name)
        .join(User, User.id == TripMember.user_id)
        .where(TripMember.trip_id.in_(trip_ids), TripMember.removed_at.is_(None))
        .order_by(TripMember.trip_id, owner_first, TripMember.joined_at, TripMember.user_id)
    )


def to_stop_record(stop: TripStop) -> StopRecord:
    return StopRecord(
        id=stop.id,
        trip_id=stop.trip_id,
        place_id=stop.place_id,
        city_id=stop.city_id,
        name=stop.name,
        description=stop.description,
        category=stop.category,
        image_url=stop.image_url,
        rating=stop.rating,
        latitude=stop.latitude,
        longitude=stop.longitude,
        sort_key=stop.sort_key,
        visited=stop.visited,
        visited_at=stop.visited_at,
        day_index=stop.day_index,
        note=stop.note,
        added_at=stop.created_at,
        updated_at=stop.updated_at,
    )


def trip_timing(trip: Trip, time_zone: str) -> TripTiming:
    """Where the trip stands today, in its city's calendar (app/domain/trip_days.py)."""
    today = city_today(time_zone, clock.utc_now())
    days = None
    if trip.start_date is not None:
        days = day_count(trip.start_date, trip.end_date)
    return TripTiming(
        status=trip_status(trip.start_date, trip.end_date, today),
        day_count=days,
        current_day=day_index_on(trip.start_date, trip.end_date, today),
    )


def live_stops_in_order(trip_id: uuid.UUID):
    """The statement for a trip's stops, in display order (used here, by the push, and by the seed)."""
    return (
        select(TripStop)
        .where(TripStop.trip_id == trip_id, TripStop.deleted_at.is_(None))
        .order_by(TripStop.sort_key, TripStop.id)
    )


class TripService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user

    async def list_saved_places(self) -> list[SavedPlaceRecord]:
        statement = (
            select(SavedPlace)
            .where(SavedPlace.user_id == self.user.id, SavedPlace.deleted_at.is_(None))
            .order_by(SavedPlace.saved_at.desc(), SavedPlace.place_id)
        )
        records = []
        for saved in (await self.db.scalars(statement)).all():
            records.append(to_saved_place_record(saved))
        return records

    async def list_trips(self) -> list[TripSummary]:
        """
        ONE query: my live memberships JOIN their trips, LEFT JOIN the live
        stops, counted per trip (GROUP BY). The member count is a correlated
        subquery (one small index lookup per trip). Phase 3 read
        `owner_id = me`; now a trip shared with you is listed like your own.
        """
        live_stop = and_(TripStop.trip_id == Trip.id, TripStop.deleted_at.is_(None))
        stop_count = func.count(TripStop.id)
        # count(*) FILTER (WHERE visited): PostgreSQL's way to count a subset in the same pass.
        visited_count = func.count(TripStop.id).filter(TripStop.visited.is_(True))
        other = TripMember.__table__.alias("other_member")
        member_count = (
            select(func.count())
            .select_from(other)
            .where(other.c.trip_id == Trip.id, other.c.removed_at.is_(None))
            .scalar_subquery()
        )
        statement = (
            select(Trip, TripMember.role, stop_count, func.cast(visited_count, Integer), member_count, City.time_zone)
            .join(TripMember, TripMember.trip_id == Trip.id)
            .join(City, City.id == Trip.city_id)
            .outerjoin(TripStop, live_stop)
            .where(
                TripMember.user_id == self.user.id,
                TripMember.removed_at.is_(None),
                Trip.deleted_at.is_(None),
            )
            .group_by(Trip.id, TripMember.role, City.time_zone)
            .order_by(Trip.created_at.desc(), Trip.id)
        )
        summaries = []
        for trip, role, stops, visited, members, time_zone in (await self.db.execute(statement)).all():
            record = to_trip_record(trip, role)
            timing = trip_timing(trip, time_zone)
            summaries.append(
                TripSummary(
                    **record.model_dump(),
                    **timing.model_dump(),
                    stop_count=stops,
                    visited_count=visited,
                    member_count=members,
                )
            )
        return summaries

    async def get_trip(self, trip_id: uuid.UUID) -> TripDetail:
        """404 for a trip that doesn't exist, was deleted, or you're not in (the same answer: don't reveal which)."""
        access = await require_access(self.db, trip_id, self.user.id, Need.VIEW)
        stops = []
        for stop in (await self.db.scalars(live_stops_in_order(trip_id))).all():
            stops.append(to_stop_record(stop))
        members = []
        for member, name in (await self.db.execute(live_members_in_order([trip_id]))).all():
            members.append(to_member_record(member, name))
        record = to_trip_record(access.trip, access.role)
        time_zone = await self.db.scalar(select(City.time_zone).where(City.id == access.trip.city_id))
        timing = trip_timing(access.trip, time_zone)
        return TripDetail(**record.model_dump(), **timing.model_dump(), stops=stops, members=members)
