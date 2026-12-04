"""
WHERE CANDIDATE PLACES COME FROM (Phase 7): a small interface, two implementations.

    PlaceSource          "give me the raw OSM elements inside this city's box"
      OverpassSource     the real Overpass API, through the resilient client
      FakePlaceSource    elements given in advance: tests, and offline development

The ingestion service (app/services/ingestion.py) only knows PlaceSource.
That's the seam that makes the whole pipeline testable without a network:
tests hand it a FakePlaceSource, or an OverpassSource whose HTTP calls are
answered by respx with RECORDED real responses (tests/fixtures/).

Kotlin analogy: a Repository interface with a Retrofit implementation and
a fake for tests.

OVERPASS'S QUIRKS, handled here:
  - the query goes in a POST form field named `data`;
  - a query that runs out of time can still answer 200, with an empty
    result and a `remark` that starts with "runtime error". We treat that
    as a failure: an empty list would look like "Lisbon has no sights";
  - an overloaded server answers 429 or 504 (the resilient client retries);
  - a broken proxy may answer 200 with an HTML page: MalformedResponseError.
"""

import json
import logging
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from app.core.config import settings
from app.core.resilient_http import CallStats, CircuitBreaker, ClientGate, ResilientClient, RetryPolicy, UpstreamError
from app.domain.osm import build_query

logger = logging.getLogger(__name__)


class MalformedResponseError(UpstreamError):
    """The service answered, but not with what it promised (not JSON, no `elements`, a runtime error)."""


@dataclass(frozen=True)
class CityArea:
    city_id: str
    south: float
    west: float
    north: float
    east: float


@dataclass
class FetchResult:
    elements: list
    stats: CallStats = field(default_factory=CallStats)


class PlaceSource(Protocol):
    async def fetch(self, area: CityArea) -> FetchResult: ...


def parse_payload(response: httpx.Response) -> list:
    """The `elements` list of an Overpass JSON answer, or MalformedResponseError."""
    try:
        payload = response.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        kind = response.headers.get("content-type", "unknown content")
        raise MalformedResponseError(f"Overpass answered {response.status_code} with {kind}, not JSON")
    if not isinstance(payload, dict) or not isinstance(payload.get("elements"), list):
        raise MalformedResponseError("Overpass's answer has no `elements` list")
    remark = payload.get("remark")
    if isinstance(remark, str) and "error" in remark.lower():
        raise MalformedResponseError(f"Overpass: {remark[:200]}")
    return payload["elements"]


class OverpassSource:
    def __init__(self, gate: ClientGate, transport: httpx.AsyncBaseTransport | None = None, **client_options):
        """
        `gate`: shared by every request of this worker process (one at a
        time, spacing, the breaker). `transport` and `client_options`
        (sleep, now, rng, policy...) are for tests.
        """
        self.gate = gate
        self.transport = transport
        self.client_options = client_options

    async def fetch(self, area: CityArea) -> FetchResult:
        query = build_query(
            area.south, area.west, area.north, area.east, settings.osm_query_limit, settings.osm_query_timeout_seconds
        )
        # The HTTP read timeout: Overpass's own limit plus a margin for the transfer.
        timeout = httpx.Timeout(10.0, read=settings.osm_query_timeout_seconds + 30.0)
        headers = {"User-Agent": settings.http_user_agent}
        async with httpx.AsyncClient(timeout=timeout, headers=headers, transport=self.transport) as http:
            client = ResilientClient(http, self.gate, **self.client_options)
            response = await client.request("POST", settings.overpass_url, data={"data": query})
            elements = parse_payload(response)
        logger.info("Overpass: %s element(s) for %s (%s request(s))", len(elements), area.city_id, client.stats.requests)
        return FetchResult(elements=elements, stats=client.stats)


class FakePlaceSource:
    """Answers from memory: {city_id: [elements]}. An unknown city has no elements."""

    def __init__(self, elements_by_city: dict[str, list] | None = None, error: Exception | None = None):
        self.elements_by_city = elements_by_city or {}
        self.error = error
        self.calls: list[str] = []

    async def fetch(self, area: CityArea) -> FetchResult:
        self.calls.append(area.city_id)
        if self.error is not None:
            raise self.error
        return FetchResult(elements=list(self.elements_by_city.get(area.city_id, [])), stats=CallStats(requests=1))


def new_gate() -> ClientGate:
    """One per worker process (app/jobs/worker.py)."""
    breaker = CircuitBreaker(
        failure_threshold=settings.osm_circuit_failures, cooldown_seconds=settings.osm_circuit_cooldown_seconds
    )
    return ClientGate(breaker=breaker, min_interval_seconds=settings.osm_min_interval_seconds)


def get_place_source(gate: ClientGate) -> PlaceSource:
    if settings.osm_provider == "fake":
        return FakePlaceSource()
    return OverpassSource(gate, policy=RetryPolicy())
