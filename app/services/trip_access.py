"""
TripAccess: "may this person do this with this trip?", answered in ONE place (Phase 4).

    VIEW    read it, pull it, see members and activity   OWNER, EDITOR, VIEWER
    EDIT    rename, add / move / tick / remove stops      OWNER, EDITOR
    MANAGE  delete it, invite, change roles, remove people OWNER

Until Phase 3 every check was `trip.owner_id == me`, repeated in each
method. With shared trips that would be wrong in a dozen places at once, so
every route and every sync operation now asks this module instead, and
tests/test_trip_permissions.py tries every route as a stranger, a viewer,
an editor and the owner.

TWO ANSWERS FOR "NO", ON PURPOSE
  - not a member (or no such trip, or deleted): NOT FOUND. A stranger must
    not learn that a trip with that id exists (the same rule as Phase 3);
  - a member whose role is too low: FORBIDDEN (INSUFFICIENT_ROLE). They can
    see the trip, so hiding it makes no sense; the app should show "Only the
    owner can do that" rather than "trip not found".

LOCKING. Writers pass lock=True: the trip row is locked (SELECT ... FOR
UPDATE) BEFORE the membership is read. Every change to a trip, its stops
and its members takes that same lock first, so "the owner removes Omar"
and "Omar adds a stop" happen one after the other, never interleaved: the
stop is either added before Omar was removed, or refused after.
"""

import uuid
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ForbiddenError, NotFoundError
from app.models import Trip, TripMember, TripRole

TRIP_NOT_FOUND = "Trip not found."


class Need(StrEnum):
    VIEW = "VIEW"
    EDIT = "EDIT"
    MANAGE = "MANAGE"


ROLES_FOR = {
    Need.VIEW: {TripRole.OWNER, TripRole.EDITOR, TripRole.VIEWER},
    Need.EDIT: {TripRole.OWNER, TripRole.EDITOR},
    Need.MANAGE: {TripRole.OWNER},
}

WHAT_NEEDS = {
    Need.EDIT: "Only the trip's owner and editors can change it.",
    Need.MANAGE: "Only the trip's owner can do that.",
}


def allows(role: TripRole, need: Need) -> bool:
    return role in ROLES_FOR[need]


class TripNotFound(Exception):
    """Not a member, no such trip, or deleted (the caller turns it into a 404 or a rejected operation)."""


class RoleTooLow(Exception):
    def __init__(self, need: Need):
        super().__init__(WHAT_NEEDS[need])
        self.message = WHAT_NEEDS[need]


class InsufficientRoleError(ForbiddenError):
    code = "INSUFFICIENT_ROLE"


@dataclass
class Access:
    trip: Trip
    role: TripRole
    member: TripMember


async def live_membership(db: AsyncSession, trip_id: uuid.UUID, user_id: uuid.UUID) -> TripMember | None:
    """The member row, if this person is in the trip right now. populate_existing: never a stale copy."""
    statement = (
        select(TripMember)
        .where(TripMember.trip_id == trip_id, TripMember.user_id == user_id, TripMember.removed_at.is_(None))
        .execution_options(populate_existing=True)
    )
    return await db.scalar(statement)


async def check_access(
    db: AsyncSession,
    trip_id: uuid.UUID,
    user_id: uuid.UUID,
    need: Need,
    lock: bool = False,
    allow_deleted: bool = False,
) -> Access:
    """
    The one check. Raises TripNotFound or RoleTooLow (plain exceptions, so
    the sync push can turn them into REJECTED operations and the REST
    routes into 404 / 403: see require_access).

    allow_deleted: DELETE_TRIP and REMOVE_STOP on a deleted trip are
    "already the wanted state", not errors, but only for members.
    """
    statement = select(Trip).where(Trip.id == trip_id).execution_options(populate_existing=True)
    if lock:
        statement = statement.with_for_update()
    trip = await db.scalar(statement)
    if trip is None:
        raise TripNotFound()
    member = await live_membership(db, trip_id, user_id)
    if member is None:
        raise TripNotFound()
    if trip.deleted_at is not None and not allow_deleted:
        raise TripNotFound()
    if not allows(member.role, need):
        raise RoleTooLow(need)
    return Access(trip=trip, role=member.role, member=member)


async def require_access(
    db: AsyncSession, trip_id: uuid.UUID, user_id: uuid.UUID, need: Need, lock: bool = False
) -> Access:
    """check_access for REST routes: 404 TRIP_NOT_FOUND-style, or 403 INSUFFICIENT_ROLE."""
    try:
        return await check_access(db, trip_id, user_id, need, lock=lock)
    except TripNotFound:
        raise NotFoundError(TRIP_NOT_FOUND)
    except RoleTooLow as error:
        raise InsufficientRoleError(error.message)
