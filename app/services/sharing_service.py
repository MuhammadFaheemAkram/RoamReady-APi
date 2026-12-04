"""
SharingService: everything about WHO is in a trip (Phase 4).

    POST   /me/trips/{id}/invites            create a share link (owner)        -> the token, ONCE
    GET    /me/trips/{id}/invites            the links still usable (owner)
    DELETE /me/trips/{id}/invites/{inviteId} revoke one (owner)
    POST   /invites/preview  {token}         "Sara invited you to Lisbon weekend"
    POST   /invites/accept   {token}         join
    GET    /me/trips/{id}/members            everyone in it (any member)
    PATCH  /me/trips/{id}/members/{userId}   change a role; OWNER hands the trip over (owner)
    DELETE /me/trips/{id}/members/{userId}   remove someone (owner)
    POST   /me/trips/{id}/leave              leave (anyone but the owner)
    GET    /me/trips/{id}/activity           the trip's history, newest first (any member)

Trip CONTENT (title, stops) still changes only through the sync push; this
service changes MEMBERSHIP, which is never done offline (an invite needs
the server anyway).

EVERY CHANGE LOCKS THE TRIP ROW FIRST (TripAccess with lock=True), the same
lock the sync push takes. So joining, leaving, removing, re-roling and
editing a trip all happen one at a time per trip:
  - two people accepting the LAST use of an invite: one gets in, the other
    gets INVITE_USED_UP (tests/test_sharing.py runs it for real);
  - "the owner removes Omar" and "Omar pushes a stop" can't interleave.

HISTORY AND PUSH: each change writes a trip_activity row in the same
transaction, and after the commit schedules the collaborator push
(app/services/trip_notify.py): a JOIN at once, the rest coalesced.
"""

import hashlib
import secrets
import uuid
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.config import settings
from app.core.exceptions import ConflictError, GoneError, NotFoundError
from app.domain.activity import describe
from app.models import ActivityKind, City, Trip, TripActivity, TripInvite, TripMember, TripRole, User
from app.schemas.sharing import (
    ActivityActor,
    ActivityItem,
    ActivityPage,
    InviteAccepted,
    InviteCreate,
    InviteCreated,
    InvitePreview,
    InviteResponse,
)
from app.schemas.sync import MemberRecord
from app.services.trip_access import Access, Need, live_membership, require_access
from app.services.trip_notify import schedule_trip_push
from app.services.trip_service import live_members_in_order, to_member_record

MAX_MEMBERS_PER_TRIP = 20
MAX_LIVE_INVITES_PER_TRIP = 20
TOKEN_BYTES = 32  # 256 random bits: unguessable, so a fast hash is safe (app/models/sharing.py)


class InviteNotFoundError(NotFoundError):
    code = "INVITE_NOT_FOUND"


class InviteExpiredError(GoneError):
    code = "INVITE_EXPIRED"


class InviteRevokedError(GoneError):
    code = "INVITE_REVOKED"


class InviteUsedUpError(GoneError):
    code = "INVITE_USED_UP"


class TripDeletedError(GoneError):
    code = "TRIP_DELETED"


class TripMembersFullError(ConflictError):
    code = "TRIP_MEMBERS_FULL"


class TooManyInvitesError(ConflictError):
    code = "TOO_MANY_INVITES"


class OwnerCannotLeaveError(ConflictError):
    code = "OWNER_CANNOT_LEAVE"


class MemberNotFoundError(NotFoundError):
    code = "MEMBER_NOT_FOUND"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def to_invite_response(invite: TripInvite) -> InviteResponse:
    return InviteResponse(
        id=invite.id,
        trip_id=invite.trip_id,
        role=invite.role,
        max_uses=invite.max_uses,
        uses=invite.uses,
        expires_at=invite.expires_at,
        created_at=invite.created_at,
    )


def add_activity(
    db: AsyncSession, trip_id: uuid.UUID, actor_id: uuid.UUID | None, kind: ActivityKind, data: dict
) -> None:
    db.add(TripActivity(trip_id=trip_id, actor_id=actor_id, kind=kind, data=data, created_at=clock.utc_now()))


async def newest_activity_id(db: AsyncSession, trip_id: uuid.UUID) -> int:
    """A new member starts here: they aren't pushed the trip's whole past."""
    newest = await db.scalar(select(func.max(TripActivity.id)).where(TripActivity.trip_id == trip_id))
    return newest or 0


async def hand_over(db: AsyncSession, trip: Trip, old_owner: TripMember, new_owner: TripMember) -> None:
    """
    Make `new_owner` the OWNER. Used by PATCH role=OWNER and by account deletion.
    ORDER MATTERS: uq_trip_members_one_owner allows ONE live owner, so the old
    owner is demoted (and flushed) BEFORE the new one is promoted.
    """
    old_owner.role = TripRole.EDITOR
    await db.flush()
    new_owner.role = TripRole.OWNER
    trip.owner_id = new_owner.user_id
    await db.flush()


class SharingService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user

    # ---------------------------------------------------------------- invites

    async def create_invite(self, trip_id: uuid.UUID, data: InviteCreate) -> InviteCreated:
        access = await require_access(self.db, trip_id, self.user.id, Need.MANAGE, lock=True)
        now = clock.utc_now()
        usable = await self.db.scalar(
            select(func.count())
            .select_from(TripInvite)
            .where(
                TripInvite.trip_id == trip_id,
                TripInvite.revoked_at.is_(None),
                TripInvite.expires_at > now,
                TripInvite.uses < TripInvite.max_uses,
            )
        )
        if usable >= MAX_LIVE_INVITES_PER_TRIP:
            raise TooManyInvitesError(f"A trip can have up to {MAX_LIVE_INVITES_PER_TRIP} open invites. Revoke one first.")

        # The token exists only in this response and on the link; we keep its hash.
        token = secrets.token_urlsafe(TOKEN_BYTES)
        invite = TripInvite(
            trip_id=access.trip.id,
            token_hash=hash_token(token),
            role=TripRole(data.role),
            created_by_id=self.user.id,
            expires_at=now + timedelta(days=data.expires_in_days),
            max_uses=data.max_uses,
            uses=0,
        )
        self.db.add(invite)
        await self.db.commit()
        response = to_invite_response(invite)
        return InviteCreated(**response.model_dump(), token=token, url=settings.invite_link_base + token)

    async def list_invites(self, trip_id: uuid.UUID) -> list[InviteResponse]:
        """The links that still work (not revoked, not expired, not used up), newest first."""
        await require_access(self.db, trip_id, self.user.id, Need.MANAGE)
        statement = (
            select(TripInvite)
            .where(
                TripInvite.trip_id == trip_id,
                TripInvite.revoked_at.is_(None),
                TripInvite.expires_at > clock.utc_now(),
                TripInvite.uses < TripInvite.max_uses,
            )
            .order_by(TripInvite.created_at.desc(), TripInvite.id)
        )
        invites = []
        for invite in (await self.db.scalars(statement)).all():
            invites.append(to_invite_response(invite))
        return invites

    async def revoke_invite(self, trip_id: uuid.UUID, invite_id: uuid.UUID) -> None:
        """Idempotent: revoking a revoked invite is fine. An id that isn't this trip's: 404."""
        await require_access(self.db, trip_id, self.user.id, Need.MANAGE, lock=True)
        invite = await self.db.scalar(
            select(TripInvite).where(TripInvite.id == invite_id, TripInvite.trip_id == trip_id)
        )
        if invite is None:
            raise InviteNotFoundError("No such invite in this trip.")
        if invite.revoked_at is None:
            invite.revoked_at = clock.utc_now()
        await self.db.commit()

    async def _find_invite(self, token: str) -> TripInvite:
        invite = await self.db.scalar(
            select(TripInvite).where(TripInvite.token_hash == hash_token(token)).execution_options(populate_existing=True)
        )
        if invite is None:
            raise InviteNotFoundError("This invite link isn't valid. Ask for a new one.")
        return invite

    def _check_usable(self, invite: TripInvite, trip: Trip) -> None:
        """The order of the checks is the order a person would want to hear them."""
        if trip.deleted_at is not None:
            raise TripDeletedError("This trip was deleted.")
        if invite.revoked_at is not None:
            raise InviteRevokedError("This invite was cancelled. Ask for a new one.")
        if invite.expires_at <= clock.utc_now():
            raise InviteExpiredError("This invite has expired. Ask for a new one.")
        if invite.uses >= invite.max_uses:
            raise InviteUsedUpError("This invite has been used up. Ask for a new one.")

    async def preview(self, token: str) -> InvitePreview:
        invite = await self._find_invite(token)
        trip = await self.db.get_one(Trip, invite.trip_id)
        mine = await live_membership(self.db, trip.id, self.user.id)
        if mine is None:
            self._check_usable(invite, trip)
        elif trip.deleted_at is not None:
            raise TripDeletedError("This trip was deleted.")
        city_name = await self.db.scalar(select(City.name).where(City.id == trip.city_id))
        inviter = None
        if invite.created_by_id is not None:
            inviter = await self.db.scalar(select(User.name).where(User.id == invite.created_by_id))
        members = await self.db.scalar(
            select(func.count())
            .select_from(TripMember)
            .where(TripMember.trip_id == trip.id, TripMember.removed_at.is_(None))
        )
        return InvitePreview(
            trip_id=trip.id,
            title=trip.title,
            city_id=trip.city_id,
            city_name=city_name,
            role=invite.role,
            invited_by=inviter,
            member_count=members,
            expires_at=invite.expires_at,
            already_member=mine is not None,
        )

    async def accept(self, token: str) -> InviteAccepted:
        """
        Join a trip. In ONE transaction, holding the trip lock:
          1. already in it? -> your role as it is; the invite isn't used up
             (tapping the link twice, or the owner tapping their own link);
          2. otherwise the invite must be usable, and the trip not full;
          3. uses + 1, and a member row (a NEW one, or the old tombstone
             brought back for someone who left and comes back);
          4. a MEMBER_JOINED history line; after the commit, a push to the others.
        Your phones then pull the whole trip: the member row's trigger wrote a
        TRIP_ACCESS change for you (app/services/sync_pull.py).
        """
        invite = await self._find_invite(token)
        trip = await self.db.scalar(
            select(Trip).where(Trip.id == invite.trip_id).with_for_update().execution_options(populate_existing=True)
        )
        # Read the invite again now that we hold the lock: another accept may
        # have used it up while we were waiting.
        await self.db.refresh(invite)

        existing = await self.db.get(TripMember, (trip.id, self.user.id), populate_existing=True)
        if existing is not None and existing.removed_at is None:
            if trip.deleted_at is not None:
                raise TripDeletedError("This trip was deleted.")
            answer = InviteAccepted(trip_id=trip.id, role=existing.role, already_member=True)
            await self.db.rollback()  # nothing to write; ends the lock (and expires the objects: answer first)
            return answer

        self._check_usable(invite, trip)
        members = await self.db.scalar(
            select(func.count())
            .select_from(TripMember)
            .where(TripMember.trip_id == trip.id, TripMember.removed_at.is_(None))
        )
        if members >= MAX_MEMBERS_PER_TRIP:
            raise TripMembersFullError(f"This trip already has {MAX_MEMBERS_PER_TRIP} people in it.")

        invite.uses = invite.uses + 1
        now = clock.utc_now()
        start_at = await newest_activity_id(self.db, trip.id)
        if existing is None:
            existing = TripMember(trip_id=trip.id, user_id=self.user.id)
            self.db.add(existing)
        existing.role = invite.role
        existing.joined_at = now
        existing.removed_at = None
        existing.last_notified_activity_id = start_at
        add_activity(self.db, trip.id, self.user.id, ActivityKind.MEMBER_JOINED, {"role": invite.role.value})
        await self.db.commit()
        await schedule_trip_push(self.db, [trip.id], self.user.id, now=True)
        return InviteAccepted(trip_id=trip.id, role=invite.role, already_member=False)

    # ---------------------------------------------------------------- members

    async def list_members(self, trip_id: uuid.UUID) -> list[MemberRecord]:
        await require_access(self.db, trip_id, self.user.id, Need.VIEW)
        members = []
        for member, name in (await self.db.execute(live_members_in_order([trip_id]))).all():
            members.append(to_member_record(member, name))
        return members

    async def _target(self, access: Access, user_id: uuid.UUID) -> tuple[TripMember, str]:
        member = await live_membership(self.db, access.trip.id, user_id)
        if member is None:
            raise MemberNotFoundError("That person isn't in this trip.")
        name = await self.db.scalar(select(User.name).where(User.id == user_id))
        return member, name

    async def change_role(self, trip_id: uuid.UUID, user_id: uuid.UUID, role: TripRole) -> MemberRecord:
        """
        Owner only. EDITOR / VIEWER: change someone's rights. OWNER: hand the
        trip over (you become an editor). Your own role: only by handing over.
        """
        access = await require_access(self.db, trip_id, self.user.id, Need.MANAGE, lock=True)
        target, name = await self._target(access, user_id)
        if target.role == role:
            return to_member_record(target, name)  # nothing to do
        if user_id == self.user.id:
            raise ConflictError("To stop being the owner, make someone else the owner.")

        if role == TripRole.OWNER:
            await hand_over(self.db, access.trip, access.member, target)
            add_activity(self.db, trip_id, self.user.id, ActivityKind.OWNER_CHANGED, {"memberName": name})
        else:
            target.role = role
            add_activity(
                self.db, trip_id, self.user.id, ActivityKind.ROLE_CHANGED, {"memberName": name, "role": role.value}
            )
        await self.db.commit()
        await schedule_trip_push(self.db, [trip_id], self.user.id)
        return to_member_record(target, name)

    async def remove_member(self, trip_id: uuid.UUID, user_id: uuid.UUID) -> None:
        access = await require_access(self.db, trip_id, self.user.id, Need.MANAGE, lock=True)
        if user_id == self.user.id:
            raise OwnerCannotLeaveError("The owner can't be removed. Make someone else the owner, or delete the trip.")
        target, name = await self._target(access, user_id)
        target.removed_at = clock.utc_now()
        add_activity(self.db, trip_id, self.user.id, ActivityKind.MEMBER_REMOVED, {"memberName": name})
        await self.db.commit()
        await schedule_trip_push(self.db, [trip_id], self.user.id)

    async def leave(self, trip_id: uuid.UUID) -> None:
        access = await require_access(self.db, trip_id, self.user.id, Need.VIEW, lock=True)
        if access.role == TripRole.OWNER:
            raise OwnerCannotLeaveError("The owner can't leave. Make someone else the owner, or delete the trip.")
        access.member.removed_at = clock.utc_now()
        add_activity(self.db, trip_id, self.user.id, ActivityKind.MEMBER_LEFT, {})
        await self.db.commit()
        await schedule_trip_push(self.db, [trip_id], self.user.id)

    # --------------------------------------------------------------- activity

    async def activity(self, trip_id: uuid.UUID, before: int | None, limit: int) -> ActivityPage:
        """
        Newest first, KEYSET paging on the id (?before=<the last id you have>):
        a new line arriving while you scroll can't shift the pages, unlike
        OFFSET. limit + 1 rows answer "is there more?".
        """
        await require_access(self.db, trip_id, self.user.id, Need.VIEW)
        statement = (
            select(TripActivity, User.id, User.name)
            .outerjoin(User, User.id == TripActivity.actor_id)
            .where(TripActivity.trip_id == trip_id)
            .order_by(TripActivity.id.desc())
            .limit(limit + 1)
        )
        if before is not None:
            statement = statement.where(TripActivity.id < before)
        rows = (await self.db.execute(statement)).all()
        items = []
        for row, actor_id, actor_name in rows[:limit]:
            actor = None
            if actor_id is not None:
                actor = ActivityActor(user_id=actor_id, name=actor_name)
            items.append(
                ActivityItem(
                    id=row.id,
                    kind=row.kind,
                    actor=actor,
                    data=row.data,
                    text=describe(row.kind, actor_name, row.data),
                    created_at=row.created_at,
                )
            )
        next_before = None
        if len(rows) > limit:
            next_before = items[-1].id
        return ActivityPage(items=items, next_before=next_before)

