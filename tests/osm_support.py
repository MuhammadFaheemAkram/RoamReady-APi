"""
Shared by the Phase 7 tests: the RECORDED Overpass answer for Lisbon, a
fake clock for the resilient client, and "import a city" in one call.

tests/fixtures/overpass_lisbon.json is a REAL Overpass response (December
2026), cut down to 14 elements that cover the interesting cases:
  - way/24341353   "Torre de Belém", name:en "Tower of Belém": a duplicate
                   of our belem-tower, but only through its English name;
  - way/39729235   "Mercado da Ribeira": the building Time Out Market is
                   in (22 m away), a different name: NOT caught by the
                   rule, an editor merges it;
  - way/494432857  a HOTEL in a palace, tagged historic=castle: skipped;
  - node/398922337 a pastry shop tagged tourism=attraction: FOOD;
  - ways with a `center`, nodes with lat/lon.
OpenStreetMap data © OpenStreetMap contributors, ODbL.
"""

import json
from pathlib import Path

from app.integrations.overpass import FakePlaceSource
from app.jobs.import_jobs import run_place_import
from app.models import ImportRun
from app.services.ingestion import request_import
from tests.conftest import TestSessionLocal

FIXTURES = Path(__file__).parent / "fixtures"
LISBON_RESPONSE = json.loads((FIXTURES / "overpass_lisbon.json").read_text(encoding="utf-8"))
LISBON_ELEMENTS = LISBON_RESPONSE["elements"]

TOWER_REF = "way/24341353"
MERCADO_REF = "way/39729235"
GARDEN_REF = "way/19647687"
HOTEL_REF = "way/494432857"
PASTRY_REF = "node/398922337"


class FakeTime:
    """A monotonic clock and a sleep that only moves it (and remembers each wait)."""

    def __init__(self):
        self.moment = 1000.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.moment

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.moment = self.moment + seconds


async def queue_import(city_id: str = "lisbon", requested_by=None) -> ImportRun:
    async with TestSessionLocal() as session:
        return await request_import(session, city_id, requested_by)


async def import_city(worker_ctx: dict, city_id: str = "lisbon", elements: list | None = None) -> ImportRun:
    """Queue a run and run its job at once, with a fake source answering `elements` (default: the recording)."""
    if elements is None:
        elements = LISBON_ELEMENTS
    run = await queue_import(city_id)
    worker_ctx["places_source"] = FakePlaceSource({city_id: elements})
    await run_place_import(worker_ctx, run.id)
    async with TestSessionLocal() as session:
        return await session.get(ImportRun, run.id)
