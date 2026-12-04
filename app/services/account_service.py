"""
The traveller's own account and settings:

    MeService        GET /me, PATCH /me (display name), POST /me/deletion (Phase 4)
    SettingsService  GET /settings, PATCH /settings
"""

import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.config import settings
from app.core.exceptions import BusinessRuleError
from app.core.rate_limit import Limit, RateLimiter
from app.core.security import verify_password
from app.models import ActivityKind, Trip, TripMember, TripRole, User, UserSettings
from app.schemas import MeUpdate, SettingsUpdate
from app.services.sharing_service import add_activity, hand_over
from app.services.trip_notify import schedule_trip_push
from app.services.trip_service import live_members_in_order

ACCOUNT_DELETED = {"reason": "ACCOUNT_DELETED"}


class WrongPasswordError(BusinessRuleError):
    code = "WRONG_PASSWORD"


def deletion_limit() -> Limit:
    # The password is checked here too: limit guesses like a login does.
    return Limit("deletion:user", settings.login_limit_per_email_per_minute)


class MeService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user

    async def update(self, data: MeUpdate) -> User:
        self.user.name = data.name
        await self.db.commit()
        return self.user

    async def delete_account(self, password: str) -> None:
        """
        POST /me/deletion (Phase 4). Gone at once, in ONE transaction.

        WHY THE PASSWORD AGAIN? The app stays logged in for 30 days. Someone
        holding an unlocked phone shouldn't be able to erase a traveller's
        trips (and hand away their shared ones) with one tap. A wrong
        password is 422, not 401: a 401 would make the app think the
        SESSION ended and log out.

        WHY NOT A BACKGROUND JOB, LIKE DEVJOURNEY? There, a learner could have
        millions of events, deleted in batches by the worker. Here a
        traveller's data is small and BOUNDED (200 trips x 100 stops, 1,000
        saved places), and, more importantly, the hand-over below must happen
        TOGETHER with the deletion: a trip half handed over, or deleted before
        its editors got it, is exactly what one transaction prevents.

        SHARED TRIPS FIRST (everything else goes by ON DELETE CASCADE):
          1. trips I OWN, with other people in them:
               - an EDITOR exists: the longest-standing one (earliest joined_at)
                 becomes the owner. Editors already plan the trip; a viewer was
                 only ever reading it, so they don't inherit it;
               - only viewers: the trip is deleted with my account. The viewers'
                 memberships are tombstoned FIRST, so their phones are told the
                 trip is gone (their TRIP_ACCESS rows: app/services/sync_pull.py).
                 A row that simply cascades away writes no change_log row;
          2. every trip I'm still IN: my membership is tombstoned, so the other
             members' phones drop me from the member list, plus a history line;
          3. the trips I still own (just me in them, or only viewers), with
             a plain DELETE: their stops, members and log rows go by CASCADE;
          4. the user row: the CASCADE removes my sessions, devices, settings,
             saved places and sync state. My name goes from trip histories and
             from stops I added in other people's trips (ON DELETE SET NULL):
             "A former member added Belém Tower".

        WHY STEP 3 IS ITS OWN STATEMENT (found by the tests): with one DELETE
        of the user, PostgreSQL ran two cascades at once: deleting my trips,
        and SET NULL on the stops I added. A SET NULL is an UPDATE, so the
        change_log trigger fired for a stop whose trip was being deleted in
        the same statement, and the log row's foreign key to that trip
        failed. Deleting my trips first leaves SET NULL only for stops in
        trips that stay (their phones get the stop again: harmless).

        The owned trips are locked in id ORDER: two people deleting accounts
        that share trips lock them in the same order, so they can't deadlock.
        """
        await RateLimiter(self.db).hit(deletion_limit(), str(self.user.id))
        if not await verify_password(password, self.user.hashed_password):
            raise WrongPasswordError("That password isn't right.")

        now = clock.utc_now()
        me = self.user.id
        told_trips: list[uuid.UUID] = []

        owned = (
            await self.db.scalars(select(Trip).where(Trip.owner_id == me).order_by(Trip.id).with_for_update())
        ).all()
        for trip in owned:
            if trip.deleted_at is not None:
                continue  # its members already have the tombstone
            my_row = None
            others = []
            for member, name in (await self.db.execute(live_members_in_order([trip.id]))).all():
                if member.user_id == me:
                    my_row = member
                else:
                    others.append((member, name))
            if not others:
                continue  # just me: the trip goes with the account

            heir = None
            heir_name = None
            for member, name in others:  # already ordered by joined_at
                if member.role == TripRole.EDITOR:
                    heir = member
                    heir_name = name
                    break
            if heir is not None:
                await hand_over(self.db, trip, my_row, heir)
                add_activity(
                    self.db, trip.id, me, ActivityKind.OWNER_CHANGED, {"memberName": heir_name, **ACCOUNT_DELETED}
                )
                my_row.removed_at = now
                told_trips.append(trip.id)
            else:
                for member, _ in others:
                    member.removed_at = now

        # Trips I'm in but don't own (the ones just handed over are done above).
        await self.db.flush()  # the session doesn't autoflush: the query must see the hand-overs
        still_in = (
            await self.db.scalars(
                select(TripMember)
                .join(Trip, Trip.id == TripMember.trip_id)
                .where(TripMember.user_id == me, TripMember.removed_at.is_(None), Trip.owner_id != me)
            )
        ).all()
        for member in still_in:
            member.removed_at = now
            add_activity(self.db, member.trip_id, me, ActivityKind.MEMBER_LEFT, dict(ACCOUNT_DELETED))
            told_trips.append(member.trip_id)

        await self.db.flush()
        await self.db.execute(delete(Trip).where(Trip.owner_id == me))
        await self.db.execute(delete(User).where(User.id == me))
        await self.db.commit()
        if told_trips:
            await schedule_trip_push(self.db, told_trips, me)


class SettingsService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user

    async def get(self) -> UserSettings:
        # The row is created with the account (AuthService.register), so it exists.
        return await self.db.get_one(UserSettings, self.user.id)

    async def update(self, data: SettingsUpdate) -> UserSettings:
        """
        Only the fields that were SENT change (model_fields_set): {} keeps
        everything, {"distanceUnit": "MI"} changes only the unit.
        """
        row = await self.get()
        sent = data.model_fields_set

        if "time_zone" in sent:
            row.time_zone = data.time_zone
        if "distance_unit" in sent:
            row.distance_unit = data.distance_unit
        if "collaborator_alerts" in sent:
            row.collaborator_alerts = data.collaborator_alerts
        if "trip_reminders" in sent:
            row.trip_reminders = data.trip_reminders

        await self.db.commit()
        return row
