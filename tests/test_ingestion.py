"""
OpenStreetMap import runs (Phase 7): asking, running, staging, the
duplicate check, and what happens when things go wrong: Overpass down or
talking nonsense, a worker crashing half-way, two workers at once.
"""

import asyncio
import random
from datetime import timedelta

import httpx
import pytest
import respx
from sqlalchemy import func, select

from app.core import clock
from app.core.config import settings
from app.integrations.overpass import FakePlaceSource, OverpassSource
from app.jobs.import_jobs import resume_stale_imports, run_place_import, weekly_place_imports
from app.models import CandidateStatus, City, ImportRun, ImportStatus, PlaceCandidate
from app.services import ingestion
from app.services.ingestion import LeaseLostError, claim_run, execute_run
from tests.conftest import API, TestSessionLocal, import_catalog, real_content
from tests.osm_support import (
    HOTEL_REF,
    LISBON_ELEMENTS,
    LISBON_RESPONSE,
    MERCADO_REF,
    TOWER_REF,
    FakeTime,
    import_city,
    queue_import,
)


async def candidates(city_id: str = "lisbon") -> dict[str, PlaceCandidate]:
    async with TestSessionLocal() as session:
        rows = (await session.scalars(select(PlaceCandidate).where(PlaceCandidate.city_id == city_id))).all()
    return {row.osm_ref: row for row in rows}


async def get_run(run_id: int) -> ImportRun:
    async with TestSessionLocal() as session:
        return await session.get(ImportRun, run_id)


# ------------------------------------------------------------------ asking


async def test_starting_an_import(client, user_client, editor_client, admin_client, imported, recorded_jobs):
    body = {"cityId": "lisbon"}
    assert (await client.post(f"{API}/admin/imports", json=body)).status_code == 401
    assert (await user_client.post(f"{API}/admin/imports", json=body)).status_code == 403
    assert (await editor_client.post(f"{API}/admin/imports", json=body)).status_code == 403  # ADMIN only

    response = await admin_client.post(f"{API}/admin/imports", json=body)
    assert response.status_code == 202, response.text
    run = response.json()
    assert (run["status"], run["attempts"], run["requestedBy"]["name"]) == ("QUEUED", 0, "Adam Admin")
    assert recorded_jobs.jobs == [("run_place_import", (run["id"],), f"import:{run['id']}:a1", 0)]

    again = await admin_client.post(f"{API}/admin/imports", json=body)
    assert again.status_code == 409 and again.json()["code"] == "IMPORT_IN_PROGRESS"
    assert (await admin_client.post(f"{API}/admin/imports", json={"cityId": "atlantis"})).status_code == 404
    # Editors may follow it.
    assert (await editor_client.get(f"{API}/admin/imports/{run['id']}")).json()["status"] == "QUEUED"


async def test_a_retired_city_cant_be_imported(admin_client, imported):
    await import_catalog(type(real_content())(cities=[city for city in real_content().cities if city.id != "rome"]))
    response = await admin_client.post(f"{API}/admin/imports", json={"cityId": "rome"})
    assert response.status_code == 409 and response.json()["code"] == "CITY_RETIRED"


async def test_one_open_run_per_city_even_at_the_same_moment(imported):
    results = await asyncio.gather(queue_import(), queue_import(), return_exceptions=True)
    assert sorted(type(result).__name__ for result in results) == ["ImportInProgressError", "ImportRun"]


# ------------------------------------------------------------------ running


async def test_a_run_stages_candidates_and_finds_the_duplicate(imported, worker_ctx):
    run = await import_city(worker_ctx)
    assert run.status == ImportStatus.SUCCEEDED and run.attempts == 1 and run.error is None
    assert run.stats == {
        "fetched": 14,
        "skipped": {"not_a_sight": 1},  # the hotel
        "collapsed": 0,
        "notLongListed": 0,
        "staged": 13,
        "new": 12,
        "duplicates": 1,
        "decided": 0,
        "requests": 1,
        "retries": 0,
    }
    staged = await candidates()
    assert HOTEL_REF not in staged
    tower = staged[TOWER_REF]
    # "Tower of Belém" vs our "Belém Tower": a similar name, 7 m apart.
    assert tower.status == CandidateStatus.DUPLICATE and tower.matched_place_id == "belem-tower"
    assert round(tower.similarity, 2) == 0.8 and tower.distance_m < 10
    # The market Time Out is in: 22 m from time-out-market, but another name.
    # The rule doesn't catch it; an editor merges it (test_moderation.py).
    assert staged[MERCADO_REF].status == CandidateStatus.NEW


async def test_the_most_notable_are_kept(imported, worker_ctx, monkeypatch):
    monkeypatch.setattr(settings, "osm_max_candidates", 5)
    run = await import_city(worker_ctx)
    assert (run.stats["staged"], run.stats["notLongListed"]) == (5, 8)
    assert TOWER_REF in await candidates()  # a Wikipedia article and an English name


async def test_importing_again_creates_no_duplicates(imported, worker_ctx):
    first = await import_city(worker_ctx)
    second = await import_city(worker_ctx)
    staged = await candidates()
    assert len(staged) == 13
    assert {row.run_id for row in staged.values()} == {second.id}  # the last run that saw them
    assert second.stats["new"] == first.stats["new"]


async def test_an_import_never_undoes_a_decision(editor_client, imported, worker_ctx):
    await import_city(worker_ctx)
    mercado = (await candidates())[MERCADO_REF]
    await editor_client.post(f"{API}/admin/candidates/{mercado.id}/reject", json={"note": "Covered by time-out-market"})

    changed = []
    for element in LISBON_ELEMENTS:
        if f"{element['type']}/{element['id']}" == MERCADO_REF:
            element = {**element, "tags": {**element["tags"], "name": "Mercado da Ribeira (renamed)"}}
        changed.append(element)
    run = await import_city(worker_ctx, elements=changed)
    row = (await candidates())[MERCADO_REF]
    assert row.status == CandidateStatus.REJECTED and row.name == "Mercado da Ribeira"  # untouched
    assert run.stats["decided"] == 1


async def test_a_city_retired_before_the_run(imported, worker_ctx):
    queued = await queue_import()
    async with TestSessionLocal() as session:
        city = await session.get(City, "lisbon")
        city.status = "RETIRED"
        await session.commit()
    worker_ctx["places_source"] = FakePlaceSource({"lisbon": LISBON_ELEMENTS})
    await run_place_import(worker_ctx, queued.id)
    run = await get_run(queued.id)
    assert (run.status, run.error) == (ImportStatus.FAILED, "the city was retired")
    assert worker_ctx["places_source"].calls == []  # never asked OpenStreetMap


# ------------------------------------------------------------------ through the real Overpass client


def overpass_source(fake: FakeTime) -> OverpassSource:
    from app.core.resilient_http import CircuitBreaker, ClientGate

    gate = ClientGate(breaker=CircuitBreaker(failure_threshold=10, now=fake.now), min_interval_seconds=0)
    return OverpassSource(gate, sleep=fake.sleep, now=fake.now, rng=random.Random(3))


async def run_with_overpass(worker_ctx: dict, fake: FakeTime) -> ImportRun:
    queued = await queue_import()
    worker_ctx["places_source"] = overpass_source(fake)
    await run_place_import(worker_ctx, queued.id)
    return await get_run(queued.id)


@pytest.fixture
def overpass():
    with respx.mock(assert_all_called=False) as router:
        yield router.post(settings.overpass_url)


async def test_the_recorded_answer_end_to_end(imported, worker_ctx, overpass):
    overpass.respond(200, json=LISBON_RESPONSE)
    run = await run_with_overpass(worker_ctx, FakeTime())
    assert run.status == ImportStatus.SUCCEEDED and run.stats["staged"] == 13

    request = overpass.calls.last.request
    form = httpx.QueryParams(request.content.decode())
    assert "(38.68,-9.24,38.8,-9.08)" in form["data"]  # Lisbon's box, south-west-north-east
    assert request.headers["user-agent"] == settings.http_user_agent  # generic: nothing personal


async def test_a_429_storm_fails_the_run_cleanly(imported, worker_ctx, overpass):
    overpass.respond(429, headers={"Retry-After": "20"})
    fake = FakeTime()
    run = await run_with_overpass(worker_ctx, fake)
    assert run.status == ImportStatus.FAILED
    assert run.error == "HTTP 429, 4 attempt(s)"
    assert overpass.call_count == 4 and fake.sleeps == [20, 20, 20]
    assert await candidates() == {}  # nothing half-done
    assert run.finished_at is not None and run.heartbeat_at is None


async def test_a_storm_that_passes(imported, worker_ctx, overpass):
    overpass.mock(
        side_effect=[httpx.ReadTimeout("slow"), httpx.Response(504), httpx.Response(200, json=LISBON_RESPONSE)]
    )
    run = await run_with_overpass(worker_ctx, FakeTime())
    assert run.status == ImportStatus.SUCCEEDED
    assert (run.stats["requests"], run.stats["retries"]) == (3, 2)


@pytest.mark.parametrize(
    "answer, error",
    [
        (httpx.Response(200, html="<html>Bad gateway, try later</html>"), "not JSON"),
        (httpx.Response(200, json={"version": 0.6}), "no `elements`"),
        (
            httpx.Response(200, json={"elements": [], "remark": "runtime error: Query timed out in \"query\" at line 3"}),
            "runtime error",
        ),
    ],
)
async def test_nonsense_fails_at_once(imported, worker_ctx, overpass, answer, error):
    overpass.mock(return_value=answer)
    run = await run_with_overpass(worker_ctx, FakeTime())
    assert run.status == ImportStatus.FAILED and error in run.error
    assert overpass.call_count == 1  # a malformed answer isn't retried
    assert await candidates() == {}


async def test_malformed_elements_are_skipped_not_fatal(imported, worker_ctx):
    broken = [{"type": "node"}, "junk", {"type": "way", "id": 5, "tags": {"name": "No centre", "leisure": "park"}}]
    outside = {"type": "node", "id": 77, "lat": 38.9, "lon": -9.1, "tags": {"name": "Far away", "tourism": "museum"}}
    run = await import_city(worker_ctx, elements=LISBON_ELEMENTS + broken + [outside])
    assert run.status == ImportStatus.SUCCEEDED
    assert run.stats["skipped"] == {"malformed": 2, "no_position": 1, "not_a_sight": 1, "outside_city": 1}
    assert run.stats["staged"] == 13


# ------------------------------------------------------------------ crashes and leases


class WorkerCrash(Exception):
    pass


async def test_a_crash_half_way_resumes_without_duplicates(imported, worker_ctx, monkeypatch, frozen_clock, recorded_jobs):
    monkeypatch.setattr(ingestion, "BATCH_SIZE", 5)
    real_stage = ingestion._stage_batch
    calls = []

    async def crash_on_second_batch(db, run, attempt, batch):
        calls.append(len(batch))
        if len(calls) == 2:
            raise WorkerCrash("the worker was killed")
        await real_stage(db, run, attempt, batch)

    monkeypatch.setattr(ingestion, "_stage_batch", crash_on_second_batch)
    queued = await queue_import()
    worker_ctx["places_source"] = FakePlaceSource({"lisbon": LISBON_ELEMENTS})
    with pytest.raises(WorkerCrash):
        await run_place_import(worker_ctx, queued.id)
    run = await get_run(queued.id)
    assert run.status == ImportStatus.RUNNING and run.attempts == 1
    assert len(await candidates()) == 5  # the first batch is durable

    # Its lease is still fresh: nobody may take it yet.
    assert "not ours" in await run_place_import(worker_ctx, queued.id)
    assert "0 stale" in await resume_stale_imports(worker_ctx)

    # 11 minutes later the lease is stale: the safety net re-queues it.
    frozen_clock.instant = clock.utc_now() + timedelta(seconds=settings.import_lease_seconds + 60)
    assert "1 stale" in await resume_stale_imports(worker_ctx)
    assert recorded_jobs.job_ids()[-1] == f"import:{queued.id}:a2"

    monkeypatch.setattr(ingestion, "_stage_batch", real_stage)
    await run_place_import(worker_ctx, queued.id)
    run = await get_run(queued.id)
    assert run.status == ImportStatus.SUCCEEDED and run.attempts == 2
    staged = await candidates()
    assert len(staged) == 13  # the first 5 were updated, not duplicated
    async with TestSessionLocal() as session:
        assert await session.scalar(select(func.count()).select_from(PlaceCandidate)) == 13


async def test_a_slow_worker_that_lost_its_lease_stops(imported, frozen_clock):
    queued = await queue_import()
    async with TestSessionLocal() as session:
        first = await claim_run(session, queued.id)
    # The first worker stalls past the lease; a second one takes the run over.
    frozen_clock.instant = clock.utc_now() + timedelta(seconds=settings.import_lease_seconds + 1)
    async with TestSessionLocal() as session:
        second = await claim_run(session, queued.id)
    assert (first.attempts, second.attempts) == (1, 2)
    # The first worker wakes up: its heartbeat carries attempt 1, the fencing token is now 2.
    async with TestSessionLocal() as session:
        with pytest.raises(LeaseLostError):
            await ingestion._heartbeat(session, queued.id, first.attempts)


async def test_two_workers_one_run(imported):
    queued = await queue_import()
    source = FakePlaceSource({"lisbon": LISBON_ELEMENTS})

    async def worker():
        async with TestSessionLocal() as session:
            return await execute_run(session, queued.id, source)

    results = await asyncio.gather(worker(), worker())
    assert sorted(result is None for result in results) == [False, True]
    assert source.calls == ["lisbon"]  # OpenStreetMap was asked once


async def test_a_lost_enqueue_is_caught_up(imported, worker_ctx, frozen_clock, recorded_jobs):
    queued = await queue_import()
    recorded_jobs.jobs.clear()  # as if Redis had been down
    frozen_clock.instant = clock.utc_now() + timedelta(seconds=settings.import_lease_seconds + 1)
    await resume_stale_imports(worker_ctx)
    assert recorded_jobs.job_ids() == [f"import:{queued.id}:a1"]


async def test_the_weekly_cron(imported, worker_ctx, recorded_jobs):
    assert await weekly_place_imports(worker_ctx) == "8 import(s) queued"
    defers = [job[3] for job in recorded_jobs.jobs]
    assert defers == [0, 300, 600, 900, 1200, 1500, 1800, 2100]  # spread out, not 8 at once
    assert await weekly_place_imports(worker_ctx) == "0 import(s) queued"  # all still open
