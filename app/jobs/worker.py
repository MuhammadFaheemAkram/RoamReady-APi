"""
THE WORKER (Phase 4, from Momentum, ConnectHub and DevJourney): a separate
process that runs RoamReady's background jobs, with arq.

    arq app.jobs.worker.WorkerSettings          (next to the API: `fastapi dev` / uvicorn)

arq is a job queue on Redis: the API enqueues "send_trip_activity(<trip>)",
any worker process picks it up when it's due.

RoamReady's FIRST worker, with ONE job so far:

    send_trip_activity   enqueued after edits (deferred to the end of a
                         5-minute window) and joins (at once)   app/jobs/trip_jobs.py

Later phases add: the trip-start reminder (Phase 5), the city pack builder
(Phase 6), OpenStreetMap imports (Phase 7).

THE API WORKS WITHOUT THE WORKER (and without Redis): edits, invites and
the activity list never wait for a job. Only the pushes need it, and a
push that was never sent is caught up by the next one for that trip
(it reads the activity rows, not a list of pending messages).
"""

import logging

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.logging import setup_logging
from app.core.push import get_sender
from app.core.queue import redis_settings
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

    functions = [send_trip_activity]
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
