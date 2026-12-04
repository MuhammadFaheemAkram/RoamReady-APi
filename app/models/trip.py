"""
A traveller's own data (Phase 3): saved places, trips and their stops.

    saved_places   (user_id, place_id)   "I want to go here"
    trips          id = the phone's UUID   "Lisbon weekend", in one city
    trip_stops     id = the phone's UUID   a place in a trip, in order, visited or not

THE PHONE CHOOSES THE IDS. A trip created offline needs an id at once (the
app shows it, adds stops to it, maybe edits it again) long before the
server hears about it. With a random UUID chosen on the phone, the id never
changes: no "temporary id -> real id" mapping after the first sync.
(Android's ids today look like "trip-<uuid>": its 7A phase drops the
"trip-" prefix, which leaves the UUID.)

SNAPSHOTS. A saved place or a stop COPIES the place's name, picture, rating
and coordinates at the moment it's added. Both apps already do this
locally (Android's SavedPlaceEntity, iOS's denormalised cityName), and for
the same reason: the catalog can change or RETIRE a place (Phase 1), but a
trip you planned keeps showing what you planned. The catalog row stays the
source for fresh data (the apps can refresh a snapshot from /places/{id}).

SOFT DELETE (`deleted_at`): a removed stop or trip is a TOMBSTONE, not a
DELETE. Other phones must hear "this was removed" in their next pull
(app/services/sync_pull.py); a row that simply vanished can't tell them.

EVERY CHANGE IS LOGGED BY THE DATABASE ITSELF. Triggers on these three
tables write a change_log row on every INSERT and every UPDATE that really
changes something (app/models/sync.py). No code path (the push service,
Phase 5's route optimizer, an admin script, a hand-written UPDATE) can
forget to.
"""

import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin
from app.models.enums import PlaceCategory


class PlaceSnapshotMixin:
    """The catalog place, as it was when the traveller added it."""

    place_id: Mapped[str] = mapped_column(ForeignKey("places.id", ondelete="RESTRICT"))
    city_id: Mapped[str] = mapped_column(ForeignKey("cities.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text)
    category: Mapped[PlaceCategory] = mapped_column(Enum(PlaceCategory, name="place_category"))
    image_url: Mapped[str] = mapped_column(String(500))
    rating: Mapped[float] = mapped_column(Float)
    latitude: Mapped[float] = mapped_column(Float)
    longitude: Mapped[float] = mapped_column(Float)


class SavedPlace(PlaceSnapshotMixin, TimestampMixin, Base):
    """
    One row per (traveller, place). Unsave = a tombstone; saving again
    brings the same row back (deleted_at = NULL, a new saved_at).
    """

    __tablename__ = "saved_places"
    __table_args__ = (
        # "My saved places, newest first": the REST list and the pull.
        Index("ix_saved_places_user_id_saved_at", "user_id", "saved_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    place_id: Mapped[str] = mapped_column(ForeignKey("places.id", ondelete="RESTRICT"), primary_key=True)
    # iOS groups saved places by city name, even offline.
    city_name: Mapped[str] = mapped_column(String(100))
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Trip(TimestampMixin, Base):
    """
    An itinerary in ONE city (both apps only offer that city's places for a
    trip). Phase 4: shared with other people through trip_members
    (app/models/sharing.py); owner_id is the member with role OWNER.

    Phase 5: optional DATES, calendar days in the CITY's time zone
    (app/domain/trip_days.py). Both or neither, at most 30 days.
    """

    __tablename__ = "trips"
    __table_args__ = (
        CheckConstraint("length(btrim(title)) between 1 and 80", name="title_length"),
        # The rules on dates, ALSO in the database: a bug (or a hand-written
        # UPDATE) can't store "ends before it starts".
        CheckConstraint("(start_date IS NULL) = (end_date IS NULL)", name="dates_together"),
        CheckConstraint("end_date >= start_date", name="dates_order"),
        CheckConstraint("end_date - start_date < 30", name="dates_length"),
        Index("ix_trips_owner_id", "owner_id"),
        # The reminder job's question: "trips starting around tomorrow". Partial:
        # only live trips with dates are in the index (most trips have none).
        Index(
            "ix_trips_start_date_live",
            "start_date",
            postgresql_where=text("deleted_at IS NULL AND start_date IS NOT NULL"),
        ),
    )

    # No default: the PHONE sends the id (see the module docstring).
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    # CASCADE: deleting an account deletes the trips it still owns. A SHARED
    # trip is handed to an editor first (app/services/account_service.py).
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    city_id: Mapped[str] = mapped_column(ForeignKey("cities.id", ondelete="RESTRICT"))
    title: Mapped[str] = mapped_column(String(80))
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TripStop(PlaceSnapshotMixin, TimestampMixin, Base):
    """
    A place in a trip. ORDER BY sort_key, id (app/domain/fractional_index.py).

    COLLATE "C": compare the keys byte by byte ("B" < "a"), exactly like
    Python and the apps do. The database's default collation sorts like a
    dictionary ("a" < "B"), which would show the stops in a different order
    on the server than on the phone.

    Phase 5: day_index (which day of the trip, 1 = the first; NULL = not
    scheduled yet), a note, and when it was visited. ONE order for the
    whole trip: a day's stops are the trip's stops with that day_index, in
    the trip's order. Moving a stop to another day doesn't touch its sort key.
    """

    __tablename__ = "trip_stops"
    __table_args__ = (
        # A place appears at most ONCE in a trip (Android's table enforces the
        # same with its primary key). Only among LIVE stops: a removed stop can
        # be added again. A PARTIAL unique index does exactly that.
        Index(
            "uq_trip_stops_trip_id_place_id_live",
            "trip_id",
            "place_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index("ix_trip_stops_trip_id_sort_key", "trip_id", "sort_key", "id"),
        # Days 1..30 (MAX_TRIP_DAYS). "Not past the trip's LAST day" needs the
        # trip row, so the push checks that (and changing the dates fixes stops).
        CheckConstraint("day_index BETWEEN 1 AND 30", name="day_index_range"),
        # NULL is "no note": an empty string would be a second way to say it.
        CheckConstraint("length(note) BETWEEN 1 AND 500", name="note_length"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    trip_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"))
    sort_key: Mapped[str] = mapped_column(String(64, collation="C"))
    visited: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    # When it was ticked (the phone's time, when it sends one: app/services/sync_push.py).
    visited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    day_index: Mapped[int | None] = mapped_column(SmallInteger)
    note: Mapped[str | None] = mapped_column(String(500))
    # Who added it: in Phase 4 several people edit one trip ("Ali added 3 stops").
    added_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TripReminder(Base):
    """
    "The reminder for this trip, for THIS start date, went out" (Phase 5).

    The cron job (app/jobs/reminder_jobs.py) INSERTs this row first, with
    ON CONFLICT DO NOTHING, and pushes only if the INSERT really added it.
    So two workers, a retried job, or a job that runs every 15 minutes all
    send the reminder exactly once. Keyed by the DATE too: move the trip to
    next month and the new start date gets its own reminder.

    Not a column on trips: every change to a trip row is synced to every
    member's phone (the change_log trigger). Bookkeeping that only the
    server cares about lives in its own table, so it doesn't make phones pull.
    """

    __tablename__ = "trip_reminders"

    trip_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), primary_key=True)
    start_date: Mapped[date] = mapped_column(Date, primary_key=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
