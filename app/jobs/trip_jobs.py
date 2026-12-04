"""
PUSHES ABOUT SHARED TRIPS, THE WORKER SIDE (Phase 4).

    send_trip_activity(trip_id)   enqueued by app/services/trip_notify.py:
                                  at the end of an edit window, or at once for a join

For each live member of the trip:
    1. the activity they haven't been told about:  rows with id > last_notified_activity_id
    2. leave out their OWN actions (Ali doesn't need "Ali added Belém Tower")
    3. something left, and collaborator alerts on?  ONE push: "Ali made 3 changes"
    4. last_notified_activity_id = the newest row seen (their own included),
       pushed or not: the next push only talks about what happens after

WHY THE JOB READS THE DATABASE INSTEAD OF ITS ARGUMENTS. The job is told
only WHICH trip; what to say comes from trip_activity and the member's
bookmark. So:
  - a job that runs twice (a retry, the join job AND the window job close
    together) finds nothing new the second time: no double push;
  - a job that never ran (Redis was down) loses nothing: the next job for
    that trip includes those changes;
  - someone who joined at 10:00 is never pushed what happened at 09:00
    (accept() starts their bookmark at the trip's newest row).

ONE JOB PER TRIP AT A TIME: pg_advisory_xact_lock on the trip id. Two
copies of the job wait for each other instead of both reading the same
bookmark and both pushing. An ADVISORY lock locks a NUMBER, not a row:
it blocks nothing else (editors pushing to the trip don't wait for FCM).
The lock is released when the transaction ends.
"""

import logging
import uuid

from sqlalchemy import select, text

from app.domain.activity import ActivityLine, push_body
from app.models import Trip, TripActivity, TripMember, User, UserSettings
from app.services.push_delivery import deliver

logger = logging.getLogger(__name__)


async def send_trip_activity(ctx: dict, trip_id: str) -> str:
    trip_uuid = uuid.UUID(trip_id)
    async with ctx["sessions"]() as db:
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"trip-push:{trip_id}"})

        trip = await db.get(Trip, trip_uuid)
        if trip is None:
            return "trip gone"

        members = (
            await db.execute(
                select(TripMember, UserSettings.collaborator_alerts)
                .join(UserSettings, UserSettings.user_id == TripMember.user_id)
                .where(TripMember.trip_id == trip_uuid, TripMember.removed_at.is_(None))
            )
        ).all()
        if not members:
            return "no members"

        # Every row ANY member hasn't been told about, read once (not once per member).
        oldest_bookmark = None
        for member, _ in members:
            if oldest_bookmark is None or member.last_notified_activity_id < oldest_bookmark:
                oldest_bookmark = member.last_notified_activity_id
        rows = (
            await db.execute(
                select(TripActivity, User.name)
                .outerjoin(User, User.id == TripActivity.actor_id)
                .where(TripActivity.trip_id == trip_uuid, TripActivity.id > oldest_bookmark)
                .order_by(TripActivity.id)
            )
        ).all()
        if not rows:
            return "nothing new"
        newest = rows[-1][0].id

        notified = 0
        for member, alerts_on in members:
            if member.last_notified_activity_id >= newest:
                continue
            lines = []
            for activity, actor_name in rows:
                if activity.id <= member.last_notified_activity_id:
                    continue
                if activity.actor_id == member.user_id:
                    continue  # their own change
                lines.append(ActivityLine(kind=activity.kind, actor_name=actor_name, data=activity.data))
            member.last_notified_activity_id = newest
            if not lines or not alerts_on:
                continue
            delivery = await deliver(
                db,
                ctx["push"],
                member.user_id,
                title=trip.title,
                body=push_body(lines),
                # Strings only (FCM's rule). The app opens the trip's screen.
                data={"type": "TRIP_ACTIVITY", "tripId": trip_id},
                # One notification per trip on the phone: the next one replaces it.
                collapse_key=f"trip-{trip_id}",
            )
            if delivery.sent > 0:
                notified = notified + 1
        await db.commit()
    logger.info("Trip %s: %s member(s) notified", trip_id, notified)
    return f"{notified} member(s) notified"

