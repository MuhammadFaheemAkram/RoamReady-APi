"""
Phase 8: OpenTelemetry tracing (app/core/tracing.py), with an in-memory
exporter instead of Jaeger: the spans a request and a job produce, how a
job's span finds the request that queued it, and (new in RoamReady) the
import job's calls to Overpass as spans of their own.
"""

import random

import pytest
import respx
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy import text

from app.core import queue as queue_module
from app.core import tracing
from app.core.config import settings
from app.core.resilient_http import CircuitBreaker, ClientGate
from app.integrations.overpass import OverpassSource
from app.jobs.import_jobs import run_place_import
from app.main import app
from tests.conftest import API, TestSessionLocal, test_engine
from tests.osm_support import LISBON_RESPONSE, FakeTime, queue_import

# Captured at import, BEFORE the autouse `recorded_jobs` fixture replaces it
# for every test: here we want the real one (with a fake Redis behind it).
REAL_ENQUEUE = queue_module.enqueue


@pytest.fixture
def spans():
    exporter = InMemorySpanExporter()
    tracing.setup_tracing("roamready-test", [test_engine.sync_engine], exporter=exporter)
    tracing.instrument_app(app)
    yield exporter
    FastAPIInstrumentor.uninstrument_app(app)
    tracing.shutdown_tracing()


def trace_of(exporter, trace_id: int) -> list:
    return [span for span in exporter.get_finished_spans() if span.context.trace_id == trace_id]


class FakeQueue:
    """Stands in for arq's pool: remembers what was enqueued."""

    def __init__(self):
        self.calls = []

    async def enqueue_job(self, function, *args, **kwargs):
        self.calls.append((function, args, kwargs))


async def hello_job(ctx: dict, name: str) -> str:
    async with TestSessionLocal() as db:
        await db.execute(text("SELECT 1"))
    return f"hello {name}"


async def failing_job(ctx: dict) -> None:
    raise RuntimeError("boom")


async def test_a_request_is_one_trace_with_its_sql(user_client, imported, spans):
    response = await user_client.get(f"{API}/me/trips")
    assert response.status_code == 200
    trace_id = int(response.headers["X-Trace-Id"], 16)

    found = trace_of(spans, trace_id)
    servers = [span for span in found if span.kind == SpanKind.SERVER]
    assert [span.name for span in servers] == ["GET /api/v1/me/trips"]
    server = servers[0]
    assert server.attributes["http.status_code"] == 200

    queries = [span for span in found if span.kind == SpanKind.CLIENT and "db.statement" in (span.attributes or {})]
    assert len(queries) >= 2  # the user, the trips: each a child in the same trace
    by_id = {span.context.span_id: span for span in found}
    for query in queries:
        # Walk up the parents: every SQL span hangs under the request's span.
        node = query
        while node.parent is not None and node.parent.span_id in by_id:
            node = by_id[node.parent.span_id]
        assert node is server


async def test_the_query_string_is_not_in_the_trace(client, imported, spans):
    """The phone's location is personal data: the logs never had it, and the traces mustn't either."""
    response = await client.get(f"{API}/places/nearby", params={"lat": 38.6916, "lng": -9.2160})
    assert response.status_code == 200
    [server] = [span for span in spans.get_finished_spans() if span.kind == SpanKind.SERVER]
    recorded = " ".join(str(value) for value in server.attributes.values())
    assert "38.69" not in recorded and "9.216" not in recorded


async def test_health_checks_are_not_traced(client, spans):
    response = await client.get("/health")
    assert response.status_code == 200
    assert "X-Trace-Id" not in response.headers
    assert [span for span in spans.get_finished_spans() if span.kind == SpanKind.SERVER] == []


async def test_a_job_continues_the_trace_of_the_request_that_queued_it(spans, monkeypatch):
    fake = FakeQueue()
    monkeypatch.setattr(queue_module, "_queue", fake)
    tracer = tracing._provider.get_tracer("test")
    with tracer.start_as_current_span("POST /api/v1/admin/imports", kind=SpanKind.SERVER) as request_span:
        assert await REAL_ENQUEUE("hello_job", "sara", job_id="hello:1")
    [(function, args, kwargs)] = fake.calls
    assert (function, args) == ("hello_job", ("sara",))
    assert kwargs["trace_context"]["traceparent"].startswith("00-")

    # ... later, in the worker process:
    result = await tracing.traced_job(hello_job)({"job_id": "hello:1", "job_try": 1}, "sara", trace_context=kwargs["trace_context"])
    assert result == "hello sara"

    found = trace_of(spans, request_span.get_span_context().trace_id)
    [job] = [span for span in found if span.name == "job hello_job"]
    assert job.kind == SpanKind.CONSUMER
    assert job.parent.span_id == request_span.get_span_context().span_id
    assert job.attributes["messaging.message.id"] == "hello:1"
    assert job.attributes["arq.result"] == "hello sara"
    [query] = [span for span in found if "db.statement" in (span.attributes or {})]
    assert query.parent.span_id == job.context.span_id


async def test_the_overpass_calls_are_spans_of_the_import_job(imported, worker_ctx, spans):
    """Where did a slow import spend its time? Each HTTP attempt is a child of the job."""
    queued = await queue_import()
    fake = FakeTime()
    gate = ClientGate(breaker=CircuitBreaker(failure_threshold=10, now=fake.now), min_interval_seconds=0)
    worker_ctx["places_source"] = OverpassSource(gate, sleep=fake.sleep, now=fake.now, rng=random.Random(3))
    with respx.mock(assert_all_called=False) as router:
        router.post(settings.overpass_url).mock(
            side_effect=[respx.MockResponse(429, headers={"Retry-After": "5"}), respx.MockResponse(200, json=LISBON_RESPONSE)]
        )
        await tracing.traced_job(run_place_import)({**worker_ctx, "job_id": f"import:{queued.id}:a1"}, queued.id)

    finished = spans.get_finished_spans()
    [job] = [span for span in finished if span.name == "job run_place_import"]
    calls = [span for span in finished if span.kind == SpanKind.CLIENT and span.attributes.get("http.method") == "POST"]
    assert [span.attributes["http.status_code"] for span in calls] == [429, 200]  # the retry is visible
    assert {span.parent.span_id for span in calls} == {job.context.span_id}
    assert calls[0].attributes["http.url"] == settings.overpass_url
    # ...and the job's SQL (claim, staging, the duplicate check) is in the same trace.
    statements = [span for span in finished if "db.statement" in (span.attributes or {})]
    assert any("place_candidates" in span.attributes["db.statement"] for span in statements)
    assert {span.context.trace_id for span in statements} == {job.context.trace_id}


async def test_a_failing_job_is_an_error_span(spans):
    with pytest.raises(RuntimeError):
        await tracing.traced_job(failing_job)({"job_id": "fail:1"})
    [job] = spans.get_finished_spans()
    assert job.status.status_code == StatusCode.ERROR
    assert job.events[0].name == "exception"


async def test_lonely_database_calls_are_not_traced(spans):
    """A query outside any request or job (a pool ping, a poll) would be a one-span trace: dropped."""
    async with test_engine.connect() as connection:
        await connection.execute(text("SELECT 1"))
    assert spans.get_finished_spans() == ()

    with tracing._provider.get_tracer("test").start_as_current_span("job something", kind=SpanKind.CONSUMER):
        async with test_engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    names = sorted(span.name for span in spans.get_finished_spans())
    # "connect" when the pool had to open a new connection for it.
    assert names in (["SELECT", "job something"], ["SELECT", "connect", "job something"])


async def test_tracing_off_changes_nothing(client, imported, monkeypatch):
    fake = FakeQueue()
    monkeypatch.setattr(queue_module, "_queue", fake)
    assert tracing.current_trace_context() == {}
    await REAL_ENQUEUE("hello_job", "sara", job_id="hello:2")
    assert "trace_context" not in fake.calls[0][2]  # the job's arguments are as before
    assert await tracing.traced_job(hello_job)({}, "omar") == "hello omar"
    response = await client.get(f"{API}/cities")
    assert "X-Trace-Id" not in response.headers
