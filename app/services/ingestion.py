"""
IMPORTING PLACES FROM OPENSTREETMAP (Phase 7): from "Import Lisbon" to a
queue of candidates an editor can review.

    POST /admin/imports {cityId}      an ADMIN asks (or the weekly cron does)
      -> request_import: an import_runs row, QUEUED, then a job for the worker
    worker: run_place_import(run_id)
      -> execute_run:
         1. CLAIM the run (QUEUED, or RUNNING with a stale lease): RUNNING,
            attempts + 1, heartbeat_at = now. One UPDATE ... WHERE ...
            RETURNING: two workers can't both win.
         2. FETCH from the PlaceSource (Overpass), with NO transaction open:
            a 45-second HTTP call must not hold a database connection or locks.
         3. PARSE (app/domain/osm.py): skip what isn't a sight, collapse
            node/way pairs, keep the most notable N.
         4. STAGE in batches of 50: upsert into place_candidates on osm_ref,
            renew the heartbeat, COMMIT. Each batch is durable on its own.
         5. CHECK FOR DUPLICATES of catalog places, in ONE SQL statement:
            the same OSM element (places.osm_ref), or a similar name
            (pg_trgm similarity >= 0.5) within 150 m (PostGIS ST_DWithin).
         6. FINISH: SUCCEEDED with the stats.

WHAT CAN GO WRONG, AND WHAT HAPPENS
  - Overpass keeps failing (429s, timeouts, 504s): the resilient client
    retries with backoff, then gives up -> the run is FAILED with the reason.
    Nothing was staged, nothing is half-done. Try again later.
  - Overpass answers nonsense (HTML, no `elements`): FAILED at once.
  - The worker DIES half-way (a deploy, a crash, a bug): the run stays
    RUNNING with an old heartbeat. resume_stale_imports (a cron) or arq's
    own retry runs it again; the claim accepts it because the lease is
    stale; staging is an UPSERT, so the batches staged before the crash
    are updated, not duplicated. "It resumes without duplicates."
  - A slow worker loses its lease and another takes over: the slow one's
    next heartbeat finds attempts changed (a FENCING TOKEN) and stops.

The candidates then wait for an editor: app/services/moderation.py.
"""

import logging
import uuid
from collections import Counter
from datetime import timedelta

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock, queue
from app.core.config import settings
from app.core.exceptions import ConflictError, NotFoundError
from app.core.resilient_http import UpstreamError
from app.domain.osm import DUPLICATE_RADIUS_M, RawPlace, collapse_duplicates, most_notable, parse_element
from app.integrations.overpass import CityArea, PlaceSource
from app.models import CandidateStatus, CatalogStatus, City, ImportRun, ImportStatus, PlaceCandidate

logger = logging.getLogger(__name__)

IMPORT_JOB = "run_place_import"
BATCH_SIZE = 50
OPEN_STATUSES = (CandidateStatus.NEW, CandidateStatus.DUPLICATE)


class ImportInProgressError(ConflictError):
    code = "IMPORT_IN_PROGRESS"


class CityNotImportableError(ConflictError):
    code = "CITY_RETIRED"


class LeaseLostError(Exception):
    """Another worker took this run over (our lease went stale): stop, it's theirs now."""


# ------------------------------------------------------------------ asking for an import


async def request_import(
    db: AsyncSession, city_id: str, requested_by: uuid.UUID | None, defer_seconds: float = 0
) -> ImportRun:
    """A QUEUED run + its job. 409 IMPORT_IN_PROGRESS if the city already has an open run."""
    city = await db.get(City, city_id)
    if city is None:
        raise NotFoundError(f"No city {city_id!r}.")
    if city.status != CatalogStatus.ACTIVE:
        raise CityNotImportableError(f"{city.name} is retired: there's nothing to import into.")
    city_name = city.name  # read now: a rollback below expires every loaded object
    run = ImportRun(
        city_id=city_id,
        status=ImportStatus.QUEUED,
        requested_by=requested_by,
        attempts=0,
        created_at=clock.utc_now(),
        stats={},
    )
    db.add(run)
    try:
        await db.flush()
    except IntegrityError:
        # The partial unique index uq_import_runs_open_city: the DATABASE
        # says no, so two clicks at the same moment can't both start one.
        await db.rollback()
        open_id = await db.scalar(
            select(ImportRun.id).where(
                ImportRun.city_id == city_id, ImportRun.status.in_([ImportStatus.QUEUED, ImportStatus.RUNNING])
            )
        )
        raise ImportInProgressError(f"{city_name} is already being imported (run {open_id}).")
    await db.commit()
    # After the commit, like every job: the worker must find the row.
    await queue.enqueue(IMPORT_JOB, run.id, job_id=f"import:{run.id}:a1", defer_seconds=defer_seconds)
    return run


# ------------------------------------------------------------------ running one


async def claim_run(db: AsyncSession, run_id: int) -> ImportRun | None:
    """
    Step 1. Take the run if it's QUEUED, or RUNNING with a stale lease (a
    dead worker). None: it's finished, or a live worker holds it.
    """
    now = clock.utc_now()
    stale_before = now - timedelta(seconds=settings.import_lease_seconds)
    run = await db.scalar(
        update(ImportRun)
        .where(
            ImportRun.id == run_id,
            (ImportRun.status == ImportStatus.QUEUED)
            | ((ImportRun.status == ImportStatus.RUNNING) & (ImportRun.heartbeat_at < stale_before)),
        )
        .values(
            status=ImportStatus.RUNNING,
            attempts=ImportRun.attempts + 1,
            started_at=func.coalesce(ImportRun.started_at, now),
            heartbeat_at=now,
            error=None,
        )
        .returning(ImportRun)
    )
    await db.commit()
    return run


async def _heartbeat(db: AsyncSession, run_id: int, attempt: int) -> None:
    """Renew the lease, but only if it's still OURS (`attempts` is the fencing token)."""
    renewed = await db.scalar(
        update(ImportRun)
        .where(ImportRun.id == run_id, ImportRun.status == ImportStatus.RUNNING, ImportRun.attempts == attempt)
        .values(heartbeat_at=clock.utc_now())
        .returning(ImportRun.id)
    )
    if renewed is None:
        await db.rollback()
        raise LeaseLostError(f"import run {run_id}: another worker took over")


async def _stage_batch(db: AsyncSession, run: ImportRun, attempt: int, batch: list[RawPlace]) -> None:
    """
    Step 4, one batch: upsert on osm_ref, then the heartbeat, then COMMIT.
    The upsert only refreshes OPEN candidates (NEW / DUPLICATE): an editor's
    decision (APPROVED / REJECTED / MERGED) is never undone by an import.
    """
    now = clock.utc_now()
    rows = []
    for place in batch:
        rows.append(
            {
                "osm_ref": place.osm_ref,
                "city_id": run.city_id,
                "run_id": run.id,
                "name": place.name,
                "category": place.category,
                "latitude": place.latitude,
                "longitude": place.longitude,
                "tags": place.tags,
                "status": CandidateStatus.NEW,
            }
        )
    statement = insert(PlaceCandidate).values(rows)
    statement = statement.on_conflict_do_update(
        index_elements=["osm_ref"],
        set_={
            "city_id": statement.excluded.city_id,
            "run_id": statement.excluded.run_id,
            "name": statement.excluded.name,
            "category": statement.excluded.category,
            "latitude": statement.excluded.latitude,
            "longitude": statement.excluded.longitude,
            "tags": statement.excluded.tags,
            "updated_at": now,
        },
        where=PlaceCandidate.status.in_(OPEN_STATUSES),
    )
    await db.execute(statement)
    await _heartbeat(db, run.id, attempt)
    await db.commit()


# Step 5 in one statement. For each OPEN candidate of this run, the best
# catalog place nearby (LATERAL = "for each row on the left, run this
# subquery"): the same OSM element first, then the most similar name, then
# the nearest. It's a duplicate if that best match is similar enough.
# Every name the element has counts (Lisbon's "Torre de Belém" only
# matches our "Belém Tower" through its name:en, "Tower of Belém").
# Retired places count too: an editor should restore one, not re-create it.
MARK_DUPLICATES_SQL = text(
    """
    UPDATE place_candidates AS candidate
    SET status = 'DUPLICATE',
        matched_place_id = best.place_id,
        similarity = best.similarity,
        distance_m = best.distance_m
    FROM (
        SELECT open_candidate.id AS candidate_id, match.place_id, match.similarity, match.distance_m
        FROM place_candidates AS open_candidate
        CROSS JOIN LATERAL (
            SELECT place.id AS place_id,
                   CASE WHEN place.osm_ref = open_candidate.osm_ref THEN 1.0
                        ELSE GREATEST(
                            similarity(roam_fold(place.name), roam_fold(open_candidate.name)),
                            similarity(roam_fold(place.name), roam_fold(open_candidate.tags ->> 'name')),
                            similarity(roam_fold(place.name), roam_fold(open_candidate.tags ->> 'int_name'))
                        )
                   END AS similarity,
                   ST_Distance(place.location, open_candidate.location) AS distance_m
            FROM places AS place
            WHERE place.osm_ref = open_candidate.osm_ref
               OR ST_DWithin(place.location, open_candidate.location, :radius_m)
            ORDER BY (place.osm_ref IS NOT DISTINCT FROM open_candidate.osm_ref) DESC, 2 DESC, 3
            LIMIT 1
        ) AS match
        WHERE open_candidate.run_id = :run_id
          AND open_candidate.status = 'NEW'
          AND match.similarity >= :threshold
    ) AS best
    WHERE candidate.id = best.candidate_id
    """
)


async def mark_duplicates(db: AsyncSession, run_id: int) -> None:
    """Step 5. Open candidates are re-checked from scratch (the catalog may have changed since last week)."""
    await db.execute(
        update(PlaceCandidate)
        .where(PlaceCandidate.run_id == run_id, PlaceCandidate.status == CandidateStatus.DUPLICATE)
        .values(status=CandidateStatus.NEW, matched_place_id=None, similarity=None, distance_m=None)
    )
    await db.execute(
        MARK_DUPLICATES_SQL,
        {"run_id": run_id, "radius_m": DUPLICATE_RADIUS_M, "threshold": settings.osm_duplicate_similarity},
    )


async def _finish(db: AsyncSession, run_id: int, attempt: int, status: ImportStatus, stats: dict, error: str | None) -> None:
    await db.execute(
        update(ImportRun)
        .where(ImportRun.id == run_id, ImportRun.attempts == attempt)
        .values(status=status, stats=stats, error=error, finished_at=clock.utc_now(), heartbeat_at=None)
    )
    await db.commit()


def _inside(area: CityArea, place: RawPlace) -> bool:
    """The box query can still return a big park whose CENTRE is outside the box."""
    return area.south <= place.latitude <= area.north and area.west <= place.longitude <= area.east


async def execute_run(db: AsyncSession, run_id: int, source: PlaceSource) -> ImportRun | None:
    """Steps 1 to 6 (see the module docstring). Returns the finished run, or None if it wasn't ours to run."""
    run = await claim_run(db, run_id)
    if run is None:
        return None
    attempt = run.attempts
    city = await db.get(City, run.city_id)
    if city is None or city.status != CatalogStatus.ACTIVE:
        await _finish(db, run_id, attempt, ImportStatus.FAILED, {}, "the city was retired")
        return await db.get(ImportRun, run_id, populate_existing=True)
    area = CityArea(city.id, city.bounds_south, city.bounds_west, city.bounds_north, city.bounds_east)
    await db.commit()  # Step 2 holds no transaction (and no connection) during the HTTP call.

    try:
        fetched = await source.fetch(area)
    except UpstreamError as error:
        logger.warning("Import run %s (%s) failed: %s", run_id, area.city_id, error)
        await _finish(db, run_id, attempt, ImportStatus.FAILED, {"fetched": 0}, str(error)[:500])
        return await db.get(ImportRun, run_id, populate_existing=True)

    # Step 3.
    skipped: Counter[str] = Counter()
    places: list[RawPlace] = []
    for element in fetched.elements:
        place, reason = parse_element(element)
        if place is None:
            skipped[reason] += 1
        elif not _inside(area, place):
            skipped["outside_city"] += 1
        else:
            places.append(place)
    places, collapsed = collapse_duplicates(places)
    kept = most_notable(places, settings.osm_max_candidates)

    # Step 4.
    for start in range(0, len(kept), BATCH_SIZE):
        await _stage_batch(db, run, attempt, kept[start : start + BATCH_SIZE])

    # Step 5, then the counts, in one transaction with the final heartbeat check.
    await _heartbeat(db, run_id, attempt)
    await mark_duplicates(db, run_id)
    counts: Counter[str] = Counter()
    rows = await db.execute(
        select(PlaceCandidate.status, func.count())
        .where(PlaceCandidate.osm_ref.in_([place.osm_ref for place in kept]))
        .group_by(PlaceCandidate.status)
    )
    for status, count in rows.all():
        counts[status.value] += count
    await db.commit()

    stats = {
        "fetched": len(fetched.elements),
        "skipped": dict(sorted(skipped.items())),
        "collapsed": collapsed,
        "notLongListed": len(places) - len(kept),
        "staged": len(kept),
        "new": counts[CandidateStatus.NEW.value],
        "duplicates": counts[CandidateStatus.DUPLICATE.value],
        # Seen again, but an editor already decided (approved / rejected / merged).
        "decided": len(kept) - counts[CandidateStatus.NEW.value] - counts[CandidateStatus.DUPLICATE.value],
        "requests": fetched.stats.requests,
        "retries": fetched.stats.retries,
    }
    await _finish(db, run_id, attempt, ImportStatus.SUCCEEDED, stats, None)
    logger.info("Import run %s (%s): %s", run_id, area.city_id, stats)
    return await db.get(ImportRun, run_id, populate_existing=True)


# ------------------------------------------------------------------ the safety net


async def stale_runs(db: AsyncSession) -> list[ImportRun]:
    """
    Runs that need a new job: RUNNING with a stale lease (the worker died),
    or QUEUED for longer than the lease (the enqueue was lost: Redis was
    down). The cron re-enqueues them; the claim decides who runs them.
    """
    stale_before = clock.utc_now() - timedelta(seconds=settings.import_lease_seconds)
    statement = (
        select(ImportRun)
        .where(
            ((ImportRun.status == ImportStatus.RUNNING) & (ImportRun.heartbeat_at < stale_before))
            | ((ImportRun.status == ImportStatus.QUEUED) & (ImportRun.created_at < stale_before))
        )
        .order_by(ImportRun.id)
    )
    return list((await db.scalars(statement)).all())
