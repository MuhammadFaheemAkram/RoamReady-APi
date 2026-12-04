"""
TripService: reading a traveller's own data (Phase 3).

    GET /me/saved-places         newest first
    GET /me/trips                newest first, with stop counts
    GET /me/trips/{tripId}       the trip and its stops, in order

WRITES DON'T COME THROUGH HERE. Every change goes through ONE door, the
sync push (app/services/sync_push.py), whether the phone is online or has
been offline for a week. Two write paths would mean two sets of rules to
keep identical. An online app simply pushes at once.

Also here: the functions that turn rows into records, shared with the pull.
"""

import uuid

from sqlalchemy import Integer, and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError
from app.models import SavedPlace, Trip, TripStop, User
from app.schemas.sync import SavedPlaceRecord, StopRecord, TripDetail, TripRecord, TripSummary

TRIP_NOT_FOUND = "Trip not found."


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


def to_trip_record(trip: Trip) -> TripRecord:
    return TripRecord(
        id=trip.id, city_id=trip.city_id, title=trip.title, created_at=trip.created_at, updated_at=trip.updated_at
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
        added_at=stop.created_at,
        updated_at=stop.updated_at,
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
        """ONE query: the trips LEFT JOIN their live stops, counted per trip (GROUP BY)."""
        live_stop = and_(TripStop.trip_id == Trip.id, TripStop.deleted_at.is_(None))
        stop_count = func.count(TripStop.id)
        # count(*) FILTER (WHERE visited): PostgreSQL's way to count a subset in the same pass.
        visited_count = func.count(TripStop.id).filter(TripStop.visited.is_(True))
        statement = (
            select(Trip, stop_count, func.cast(visited_count, Integer))
            .outerjoin(TripStop, live_stop)
            .where(Trip.owner_id == self.user.id, Trip.deleted_at.is_(None))
            .group_by(Trip.id)
            .order_by(Trip.created_at.desc(), Trip.id)
        )
        summaries = []
        for trip, stops, visited in (await self.db.execute(statement)).all():
            summaries.append(
                TripSummary(
                    id=trip.id,
                    city_id=trip.city_id,
                    title=trip.title,
                    created_at=trip.created_at,
                    updated_at=trip.updated_at,
                    stop_count=stops,
                    visited_count=visited,
                )
            )
        return summaries

    async def get_trip(self, trip_id: uuid.UUID) -> TripDetail:
        """404 for a trip that doesn't exist, was deleted, or isn't yours (the same answer: don't reveal which)."""
        trip = await self.db.scalar(
            select(Trip).where(Trip.id == trip_id, Trip.owner_id == self.user.id, Trip.deleted_at.is_(None))
        )
        if trip is None:
            raise NotFoundError(TRIP_NOT_FOUND)
        stops = []
        for stop in (await self.db.scalars(live_stops_in_order(trip.id))).all():
            stops.append(to_stop_record(stop))
        return TripDetail(
            id=trip.id,
            city_id=trip.city_id,
            title=trip.title,
            created_at=trip.created_at,
            updated_at=trip.updated_at,
            stops=stops,
        )
