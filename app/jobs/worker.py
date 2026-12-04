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

    run_place_import     Phase 7: one OpenStreetMap import run (the only code that
                         calls Overpass)                          app/jobs/import_jobs.py
    weekly_place_imports Phase 7, a CRON job: Mondays 03:00 UTC, every active city
    resume_stale_imports Phase 7, a CRON job: every 10 minutes, runs whose worker died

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

from arq import cron, func

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.logging import setup_logging
from app.core.push import get_sender
from app.core.queue import redis_settings
from app.core.tracing import setup_tracing, shutdown_tracing, traced_job
from app.integrations.overpass import new_gate
from app.jobs.import_jobs import resume_stale_imports, run_place_import, weekly_place_imports
from app.jobs.pack_jobs import build_pack, refresh_packs
from app.jobs.reminder_jobs import send_trip_reminders
from app.jobs.trip_jobs import send_trip_activity


async def startup(ctx: dict) -> None:
    setup_logging(settings.log_level, settings.log_json)
    # arq's CLI gives its own logger a handler; without this, each of its lines
    # would ALSO reach ours (the root logger) and be printed twice.
    logging.getLogger("arq").propagate = False
    ctx["sessions"] = SessionLocal
    # Phase 8: OpenTelemetry, when OTEL_ENABLED. Every job below is wrapped
    # in traced_job: one span per run (app/core/tracing.py).
    from app.core.database import engine

    setup_tracing("roamready-worker", [engine.sync_engine])
    # The push sender (FCM or log), created once: initializing the Firebase
    # app reads the service-account key and sets up its HTTP client.
    ctx["push"] = get_sender()
    # Phase 7: Overpass's lock, spacing and circuit breaker, shared by every
    # import job of this process (app/core/resilient_http.py).
    ctx["osm_gate"] = new_gate()


async def shutdown(ctx: dict) -> None:
    from app.core.database import engine

    await engine.dispose()
    shutdown_tracing()


class WorkerSettings:
    """What `arq app.jobs.worker.WorkerSettings` reads."""

    # An import may wait ~45 s for Overpass, plus retries and backoff: its
    # own timeout, longer than the default 60 s of the quick jobs.
    # Phase 8: traced_job keeps each function's name (arq finds jobs by it).
    functions = [traced_job(send_trip_activity), traced_job(build_pack), func(traced_job(run_place_import), timeout=900)]
    cron_jobs = [
        cron(traced_job(send_trip_reminders), minute={0, 15, 30, 45}, run_at_startup=True),
        cron(traced_job(refresh_packs), minute=5, run_at_startup=True),
        cron(traced_job(weekly_place_imports), weekday="mon", hour=3, minute=0),
        cron(traced_job(resume_stale_imports), minute={2, 12, 22, 32, 42, 52}),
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
