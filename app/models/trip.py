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
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, Enum, Float, ForeignKey, Index, String, Text, text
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
    Phase 5 adds dates.
    """

    __tablename__ = "trips"
    __table_args__ = (
        CheckConstraint("length(btrim(title)) between 1 and 80", name="title_length"),
        Index("ix_trips_owner_id", "owner_id"),
    )

    # No default: the PHONE sends the id (see the module docstring).
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    # CASCADE: deleting an account deletes the trips it still owns. A SHARED
    # trip is handed to an editor first (app/services/account_service.py).
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    city_id: Mapped[str] = mapped_column(ForeignKey("cities.id", ondelete="RESTRICT"))
    title: Mapped[str] = mapped_column(String(80))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TripStop(PlaceSnapshotMixin, TimestampMixin, Base):
    """
    A place in a trip. ORDER BY sort_key, id (app/domain/fractional_index.py).

    COLLATE "C": compare the keys byte by byte ("B" < "a"), exactly like
    Python and the apps do. The database's default collation sorts like a
    dictionary ("a" < "B"), which would show the stops in a different order
    on the server than on the phone.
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
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    trip_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"))
    sort_key: Mapped[str] = mapped_column(String(64, collation="C"))
    visited: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    # Who added it: in Phase 4 several people edit one trip ("Ali added 3 stops").
    added_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
