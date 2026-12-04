"""
The `users` table: one row per traveller account.

    email     private: only the owner sees it (GET /me)
    name      "Sara Ahmed", shown in the app, and (Phase 4) to the people
              you share a trip with
    hashed_password   NEVER the password itself, only its Argon2 hash
    role      TRAVELLER / EDITOR / ADMIN (app/models/enums.py)

Both apps had no accounts at all: saved places and trips lived on one
phone, with no owner, and were lost on reinstall. With a server, they
belong to a user (Phase 3), so they follow the person to a new phone and
across Android and iOS.
"""

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, Enum, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import UserRole

if TYPE_CHECKING:
    from app.models.user_settings import UserSettings


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "users"

    # Stored lower-case (the schema normalizes it), so UNIQUE is enough to stop
    # "Ali@x.com" and "ali@x.com" from both registering. 320 = max email length.
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(50))
    hashed_password: Mapped[str] = mapped_column(String(255))

    # Everyone signs up as a TRAVELLER; only an admin can promote someone
    # (Phase 6 adds the tools that use the other roles).
    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, name="user_role"), default=UserRole.TRAVELLER, server_default=UserRole.TRAVELLER.value
    )

    # A disabled account can't use the API (403), but its data is kept.
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # One-to-one. lazy="raise": async code must load it on purpose
    # (selectinload / a separate query), never by accident.
    settings: Mapped["UserSettings"] = relationship(back_populates="user", lazy="raise")

    @property
    def is_active(self) -> bool:
        return self.disabled_at is None

    def __repr__(self) -> str:
        return f"<User {self.email}>"
