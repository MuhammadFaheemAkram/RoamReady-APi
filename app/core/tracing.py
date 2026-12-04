"""
TRACING (Phase 8, from DevJourney): OpenTelemetry, from a request to the
database, Redis, the background job it started and that job's calls to
OpenStreetMap, in one picture (Jaeger).

    OTEL_ENABLED=true                                  (off by default; on in Docker Compose)
    OTEL_EXPORTER_ENDPOINT=http://localhost:4318       where the spans go (OTLP over HTTP)
    OTEL_SAMPLE_RATIO=1.0                              keep every trace (0.1 = one in ten)

WHAT A TRACE IS
A TRACE is one unit of work, e.g. "POST /admin/imports". It's a tree of
SPANS: each span is one timed step with a name and attributes.

    POST /api/v1/admin/imports                       18 ms   (FastAPI, SERVER)
      ├─ SELECT ... FROM cities                       1 ms   (SQLAlchemy, CLIENT)
      ├─ INSERT INTO import_runs                      1 ms
      ├─ EVALSHA (arq enqueue)                        1 ms   (Redis, CLIENT)
      └─ job run_place_import                        41 s    (the worker, CONSUMER: another process!)
           ├─ UPDATE import_runs SET status=RUNNING ...
           ├─ POST overpass-api.de/api/interpreter   38 s    (httpx, CLIENT: the third party)
           ├─ INSERT INTO place_candidates ... x 3
           └─ UPDATE place_candidates ... (the duplicate check)

The httpx span is RoamReady's addition: "the import was slow" becomes "the
import waited 38 s for Overpass", or "Overpass answered in 2 s and the
duplicate query took 30". Each retry of the resilient client is its own
span, so a 429 storm is visible as a row of short red bars.

Android analogy: Firebase Performance traces, but across processes: the
worker's span lands in the same tree as the request that queued it.

HOW THE WORKER'S SPAN FINDS ITS PARENT
Spans of one process share a "current span" (a ContextVar). Across
processes, the context travels as a W3C `traceparent` string (the same
header browsers and gateways use):

    queue.enqueue()   carrier = {"traceparent": "00-<trace id>-<span id>-01"}
                      -> passed to the job as its `trace_context` keyword argument
    traced_job()      reads it in the worker and starts the job's span as a CHILD

Only jobs queued BY A REQUEST carry one (a trip's push, a pack build after
an edit, an import an admin started). The cron jobs (reminders, the pack
refresh, the weekly imports) start their own traces.

NOISE CONTROL: arq polls Redis twice a second; the pool pings the database.
Those calls happen outside any request or job, so they'd each become a
one-span trace, thousands per hour. The sampler drops any CLIENT span that
has no parent (`SkipOrphanClientSpans`): a Redis or SQL call only shows up
as part of the work that made it.
"""

import functools
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from opentelemetry import propagate, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.sampling import Decision, ParentBased, Sampler, SamplingResult, TraceIdRatioBased
from opentelemetry.trace import SpanKind
from sqlalchemy.engine import Engine

from app.core.config import settings

logger = logging.getLogger(__name__)

# Set by setup_tracing(); None = tracing is off and everything here is a no-op.
_provider: TracerProvider | None = None


class SkipOrphanClientSpans(Sampler):
    """
    Decides for ROOT spans only (ParentBased below handles children: they
    follow their parent's decision, so a trace is never half-kept).
    """

    def __init__(self, ratio: float):
        self._ratio = TraceIdRatioBased(ratio)

    def should_sample(self, parent_context, trace_id, name, kind=None, attributes=None, links=None, trace_state=None):
        if kind == SpanKind.CLIENT:
            # A database or Redis call with nobody above it: arq's polling, pool pings.
            return SamplingResult(Decision.DROP)
        return self._ratio.should_sample(parent_context, trace_id, name, kind, attributes, links, trace_state)

    def get_description(self) -> str:
        return f"SkipOrphanClientSpans({self._ratio.get_description()})"


def setup_tracing(service_name: str, engines: Sequence[Engine], exporter: SpanExporter | None = None) -> TracerProvider | None:
    """
    Turns tracing on for this process (API or worker), if OTEL_ENABLED or an
    exporter is given (the tests pass an in-memory one). Instruments the
    given SQLAlchemy engines (their .sync_engine), every Redis client and
    every httpx client (the Overpass calls).
    """
    global _provider
    if exporter is None and not settings.otel_enabled:
        return None
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.redis import RedisInstrumentor
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    provider = TracerProvider(
        resource=Resource.create({"service.name": service_name, "service.version": settings.app_version}),
        sampler=ParentBased(root=SkipOrphanClientSpans(settings.otel_sample_ratio)),
    )
    if exporter is None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        # BATCH: spans are collected and sent every few seconds by a
        # background thread; a request never waits for Jaeger.
        endpoint = settings.otel_exporter_endpoint.rstrip("/") + "/v1/traces"
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
        logger.info("Tracing on: %s -> %s", service_name, endpoint)
    else:
        provider.add_span_processor(SimpleSpanProcessor(exporter))

    for engine in engines:
        # skip_dep_check: the instrumentation declares "sqlalchemy < 2.1" (not
        # yet certified for 2.1) and, without this, instruments NOTHING (one
        # log line, easy to miss: found by tests/test_tracing.py). It only
        # uses the engine events before/after_cursor_execute and handle_error,
        # unchanged in 2.1; the tests check the SQL spans really appear, so an
        # upgrade that breaks it fails there, not silently in production.
        SQLAlchemyInstrumentor().instrument(engine=engine, tracer_provider=provider, skip_dep_check=True)
    RedisInstrumentor().instrument(tracer_provider=provider)
    # Every httpx client created from now on: a CLIENT span per request, with
    # the method, URL and status. Inside a job it's a child of the job's span;
    # outside one (the tests' own client) it's an orphan and dropped above.
    HTTPXClientInstrumentor().instrument(tracer_provider=provider)
    _provider = provider
    return provider


def drop_query_string(span, scope: dict) -> None:
    """
    The instrumentation records the full URL, query string included, in
    `http.url`. RoamReady's query strings carry the phone's LOCATION
    (/places/nearby?lat=&lng=, /cities/locate) and what people search for:
    personal data that the request log already leaves out (middleware.py),
    and the traces must too. Called as the server span starts.
    (Found by tests/test_tracing.py; DevJourney's traces had the same gap
    for search text.)
    """
    if span is None or not span.is_recording():
        return
    host = dict(scope.get("headers") or []).get(b"host", b"").decode("latin1")
    span.set_attribute("http.url", f"{scope.get('scheme', 'http')}://{host}{scope.get('path', '')}")


def instrument_app(app) -> None:
    """
    A SERVER span per request (not for /health and /ready: load balancers
    call them every few seconds), with no query string (drop_query_string)
    and without the 2-3 "http send" child spans the ASGI layer adds to
    every response (noise: they only time handing bytes to Uvicorn).
    """
    if _provider is None:
        return
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=_provider,
        excluded_urls="/health,/ready",
        server_request_hook=drop_query_string,
        exclude_spans=["send", "receive"],
    )
    # Starlette builds its middleware stack on the first request; an app
    # that already served requests (the tests) must rebuild it.
    app.middleware_stack = None


def shutdown_tracing() -> None:
    """At process exit: send the spans still waiting in the batch, then stop. Also undoes the instrumentation."""
    global _provider
    if _provider is None:
        return
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.redis import RedisInstrumentor
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    SQLAlchemyInstrumentor().uninstrument()
    RedisInstrumentor().uninstrument()
    HTTPXClientInstrumentor().uninstrument()
    _provider.shutdown()
    _provider = None


def current_trace_context() -> dict[str, str]:
    """{"traceparent": ...} for the span running now; {} when tracing is off or no span is active."""
    if _provider is None:
        return {}
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return carrier


def current_trace_id() -> str | None:
    """The 32-hex-digit trace id, for logs and the X-Trace-Id header (None without a span)."""
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return None
    return format(context.trace_id, "032x")


def traced_job(function: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """
    Wraps an arq job function: one CONSUMER span per run, a child of the
    request that queued it when a `trace_context` came along.
    functools.wraps keeps the name: arq registers jobs by it.
    """

    @functools.wraps(function)
    async def run(ctx: dict, *args: Any, trace_context: dict[str, str] | None = None, **kwargs: Any) -> Any:
        if _provider is None:
            return await function(ctx, *args, **kwargs)
        parent = propagate.extract(trace_context or {})
        tracer = _provider.get_tracer("roamready.jobs")
        attributes = {
            "messaging.system": "arq",
            "messaging.operation.type": "process",
            "messaging.message.id": str(ctx.get("job_id", "-")),
            "arq.job_try": int(ctx.get("job_try") or 1),
        }
        # start_as_current_span records an exception and marks the span as an
        # ERROR by itself (and re-raises it: arq still sees the failure).
        with tracer.start_as_current_span(f"job {function.__name__}", context=parent, kind=SpanKind.CONSUMER, attributes=attributes) as span:
            result = await function(ctx, *args, **kwargs)
            if result is not None:
                span.set_attribute("arq.result", str(result)[:200])
            return result

    return run
