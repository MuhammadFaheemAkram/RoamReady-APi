"""
The `user_settings` table: ONE row per user, created with the account.

    time_zone       IANA name ("Asia/Karachi"), the zone the traveller LIVES
                    in. The apps send the phone's zone after login and when it
                    changes. (A TRIP's days use the CITY's zone instead:
                    "Day 1 in Tokyo" is Tokyo's day. See cities.time_zone.)
    distance_unit   KM or MI: how the apps show distances from Phase 2
                    ("850 m", "0.5 mi"). The server always calculates in
                    METRES; the unit is only for display, so the apps can
                    format it themselves.
    collaborator_alerts  Phase 4: push me when someone else changes a trip
                    I share ("Ali added Belém Tower"). On by default; the
                    app's switch turns it off on EVERY phone of the account.
    trip_reminders  Phase 5: "your trip starts tomorrow", at 18:00 in the
                    trip's city, the day before. On by default. (iOS has no
                    push: its app schedules the same reminder locally.)

WHAT IS NOT HERE (and why)
Look at the apps' Settings screens today: dark mode / theme, dynamic color,
auto-sync, cache expiry, and "Reset demo data". All of them describe THIS
PHONE, not the person:
  - theme and dynamic color: a dark phone and a light tablet are both fine;
  - auto-sync and cache expiry: how much data THIS device downloads (a
    phone on a roaming SIM wants less than a tablet on Wi-Fi);
  - reset demo data: a portfolio tool, not an account feature.
So they stay in DataStore / UserDefaults, as in DevJourney and ConnectHub.
Rule of thumb: if it should follow you to a NEW phone, it's an account
setting (server); if it describes THIS phone, it's a device setting.

The primary key IS the user id: one row per user, enforced for free.
"""

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, Enum, ForeignKey, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin
from app.models.enums import DistanceUnit

if TYPE_CHECKING:
    from app.models.user import User

DEFAULT_TIME_ZONE = "UTC"


class UserSettings(TimestampMixin, Base):
    __tablename__ = "user_settings"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)

    time_zone: Mapped[str] = mapped_column(String(64), default=DEFAULT_TIME_ZONE, server_default=DEFAULT_TIME_ZONE)

    distance_unit: Mapped[DistanceUnit] = mapped_column(
        Enum(DistanceUnit, name="distance_unit"), default=DistanceUnit.KM, server_default=DistanceUnit.KM.value
    )

    collaborator_alerts: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))

    trip_reminders: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))

    user: Mapped["User"] = relationship(back_populates="settings", lazy="raise")
