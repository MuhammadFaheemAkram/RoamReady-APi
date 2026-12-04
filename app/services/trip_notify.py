"""
WHEN TO PUSH ABOUT A SHARED TRIP (Phase 4): the API's side. The worker's
side, which builds and sends the notifications, is app/jobs/trip_jobs.py.

    schedule_trip_push(db, trip_ids, actor_id)               an edit: coalesced
    schedule_trip_push(db, trip_ids, actor_id, now=True)     someone joined: at once

COALESCING ("one push per 5 minutes"). Ali reorders five stops and renames
the trip: six operations, maybe in three pushes a minute apart. Six
notifications on Sara's phone would make her mute the app. So time is cut
into WINDOWS (TRIP_PUSH_WINDOW_SECONDS, 300) and every change in one window
enqueues the SAME job id:

    trip-activity:<tripId>:<window number>    deferred to the END of the window

arq ignores a job id it already has, so the window gets ONE job, however
many edits it had. When it runs, it sends each member ONE push about
everything they haven't been told yet ("Ali made 6 changes"). The job
reads trip_activity rows, not the jobs' arguments, so lost or duplicate
jobs can't make a push lie or repeat itself (app/jobs/trip_jobs.py).

A JOIN IS NEWS RIGHT AWAY: "Ali joined Lisbon weekend" shouldn't wait up to
5 minutes, so it gets its own job id and no delay.

ONLY SHARED TRIPS. Most trips have one member; a job for them would find
nobody to tell. One query picks the trips that have someone ELSE in them.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock, queue
from app.core.config import settings
from app.models import TripMember

JOB_NAME = "send_trip_activity"


def window_job(trip_id: uuid.UUID, window: int) -> str:
    return f"trip-activity:{trip_id}:{window}"


async def trips_with_others(db: AsyncSession, trip_ids, actor_id: uuid.UUID) -> list[uuid.UUID]:
    statement = select(TripMember.trip_id).distinct().where(
        TripMember.trip_id.in_(list(trip_ids)),
        TripMember.user_id != actor_id,
        TripMember.removed_at.is_(None),
    )
    return list((await db.scalars(statement)).all())


async def schedule_trip_push(db: AsyncSession, trip_ids, actor_id: uuid.UUID, now: bool = False) -> None:
    """Call AFTER the commit: a push about a change that rolled back would be a lie."""
    shared = await trips_with_others(db, trip_ids, actor_id)
    if not shared:
        return
    window_seconds = settings.trip_push_window_seconds
    timestamp = clock.utc_now().timestamp()
    window = int(timestamp // window_seconds)
    for trip_id in shared:
        if now:
            # Unique per call: never swallowed by an edit window's job.
            await queue.enqueue(JOB_NAME, str(trip_id), job_id=f"trip-activity-now:{trip_id}:{uuid.uuid4()}")
        else:
            seconds_left = (window + 1) * window_seconds - timestamp
            await queue.enqueue(JOB_NAME, str(trip_id), job_id=window_job(trip_id, window), defer_seconds=seconds_left)
