"""
THE WORKER (Phase 4, from Momentum, ConnectHub and DevJourney): a separate
process that runs RoamReady's background jobs, with arq.

    arq app.jobs.worker.WorkerSettings          (next to the API: `fastapi dev` / uvicorn)

arq is a job queue on Redis: the API enqueues "send_trip_activity(<trip>)",
any worker process picks it up when it's due.

RoamReady's worker runs:

    send_trip_activity   enqueued after edits (deferred to the end of a
                         5-minute window) and joins (at once)   app/jobs/trip_jobs.py
    send_trip_reminders  Phase 5, a CRON job: every 15 minutes, "your
                         trip starts tomorrow" at 18:00 in each trip's city   app/jobs/reminder_jobs.py

    build_pack           Phase 6: a city's offline pack, after an editor's change
    refresh_packs        Phase 6, a CRON job: every hour, build what's missing and
                         remove old packs                         app/jobs/pack_jobs.py

Phase 7 adds OpenStreetMap imports.

CRON IN ARQ: `cron(function, minute={0, 15, 30, 45})` runs the function
at those minutes of every hour. Each run has a job id made from its
scheduled time, so with TWO worker processes it still runs once per slot
(the second enqueue of the same id is ignored). run_at_startup: a worker
started at 18:07 doesn't wait until 18:15 for the reminders that are due.

THE API WORKS WITHOUT THE WORKER (and without Redis): edits, invites and
the activity list never wait for a job. Only the pushes need it, and a
push that was never sent is caught up by the next one for that trip
(it reads the activity rows, not a list of pending messages).
"""

import logging

from arq import cron

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.logging import setup_logging
from app.core.push import get_sender
from app.core.queue import redis_settings
from app.jobs.pack_jobs import build_pack, refresh_packs
from app.jobs.reminder_jobs import send_trip_reminders
from app.jobs.trip_jobs import send_trip_activity


async def startup(ctx: dict) -> None:
    setup_logging(settings.log_level, settings.log_json)
    # arq's CLI gives its own logger a handler; without this, each of its lines
    # would ALSO reach ours (the root logger) and be printed twice.
    logging.getLogger("arq").propagate = False
    ctx["sessions"] = SessionLocal
    # The push sender (FCM or log), created once: initializing the Firebase
    # app reads the service-account key and sets up its HTTP client.
    ctx["push"] = get_sender()


async def shutdown(ctx: dict) -> None:
    from app.core.database import engine

    await engine.dispose()


class WorkerSettings:
    """What `arq app.jobs.worker.WorkerSettings` reads."""

    functions = [send_trip_activity, build_pack]
    cron_jobs = [
        cron(send_trip_reminders, minute={0, 15, 30, 45}, run_at_startup=True),
        cron(refresh_packs, minute=5, run_at_startup=True),
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = redis_settings()
    max_jobs = settings.worker_max_jobs
    job_completion_wait = settings.worker_shutdown_wait_seconds
    job_timeout = 60
    # A finished job's id is remembered this long; an enqueue with the same
    # id is ignored meanwhile. Two windows: a late edit can't restart a
    # window that already sent its push.
    keep_result = settings.trip_push_window_seconds * 2
