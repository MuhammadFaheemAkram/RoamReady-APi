"""
OPENSTREETMAP IMPORTS, THE WORKER SIDE (Phase 7).

    run_place_import(run_id)   enqueued by POST /admin/imports and the weekly cron
    weekly_place_imports()     cron, Mondays 03:00 UTC: one run per active city
    resume_stale_imports()     cron, every 10 minutes: re-enqueue runs whose
                               worker died (stale lease) or whose job was lost

THE NETWORK ONLY HAPPENS HERE. The API never calls Overpass: a request
that waited 45 s for a third party would hold a connection and time out
on the phone. The API queues a run and answers 202; the worker does the
slow, failure-prone part, with the resilient client.

ONE GATE PER WORKER PROCESS. ctx["osm_gate"] (created in worker startup)
holds the lock (one Overpass request at a time), the politeness spacing
and the circuit breaker: every import job in this process shares them.

The weekly runs are spread out: each city's job is deferred a few minutes
more than the previous one, so 8 cities aren't 8 heavy Overpass queries
in the same second (and, with one request at a time, none waits long on
the lock).
"""

import logging

from sqlalchemy import select

from app.core import queue
from app.integrations.overpass import get_place_source
from app.models import CatalogStatus, City
from app.services.ingestion import IMPORT_JOB, ImportInProgressError, execute_run, request_import, stale_runs

logger = logging.getLogger(__name__)

WEEKLY_SPACING_SECONDS = 300


async def run_place_import(ctx: dict, run_id: int) -> str:
    source = ctx.get("places_source") or get_place_source(ctx["osm_gate"])
    async with ctx["sessions"]() as db:
        run = await execute_run(db, run_id, source)
    if run is None:
        return f"run {run_id}: not ours (finished, or another worker holds it)"
    if run.error:
        return f"run {run_id} {run.city_id}: {run.status.value}: {run.error}"
    return f"run {run_id} {run.city_id}: {run.status.value}, {run.stats.get('new', 0)} new, {run.stats.get('duplicates', 0)} duplicates"


async def weekly_place_imports(ctx: dict) -> str:

    started = []
    async with ctx["sessions"]() as db:
        city_ids = (
            await db.scalars(select(City.id).where(City.status == CatalogStatus.ACTIVE).order_by(City.id))
        ).all()
        for city_id in city_ids:
            try:
                run = await request_import(db, city_id, None, defer_seconds=len(started) * WEEKLY_SPACING_SECONDS)
            except ImportInProgressError:
                continue  # still running from before: leave it
            started.append(f"{city_id}#{run.id}")
    logger.info("Weekly OpenStreetMap imports queued: %s", started)
    return f"{len(started)} import(s) queued"


async def resume_stale_imports(ctx: dict) -> str:
    resumed = []
    async with ctx["sessions"]() as db:
        for run in await stale_runs(db):
            # A new job id per attempt: arq remembers finished job ids for a while
            # and would silently ignore the old one.
            await queue.enqueue(IMPORT_JOB, run.id, job_id=f"import:{run.id}:a{run.attempts + 1}")
            resumed.append(run.id)
    if resumed:
        logger.warning("Re-queued stale import runs: %s", resumed)
    return f"{len(resumed)} stale run(s) re-queued"
