"""
Application entry point.

Run (project root, virtual env active):
    fastapi dev app/main.py --port 8010
    arq app.jobs.worker.WorkerSettings        (Phase 4: the worker, for pushes)

Docs:  http://127.0.0.1:8010/docs
(8000 Movie, 8001 SpendWise, 8002 Evently, 8003/8005 fake push providers,
8004 Momentum, 8006/8007 ConnectHub, 8008 DevJourney.)

ONE PROCESS, ONE EVENT LOOP (as in every async project so far): every
`async def` endpoint runs on it, taking turns at each `await`.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.router import api_router
from app.api.routes import health, packs
from app.core.config import settings
from app.core.database import engine
from app.core.queue import close_queue
from app.core.exceptions import register_exception_handlers
from app.core.logging import setup_logging
from app.core.middleware import request_context_middleware
from app.core.tracing import instrument_app, setup_tracing, shutdown_tracing

# Configure logging FIRST, so everything below can log.
setup_logging(settings.log_level, settings.log_json)
logger = logging.getLogger(__name__)
# Phase 8: OpenTelemetry, when OTEL_ENABLED (app/core/tracing.py).
setup_tracing("roamready-api", [engine.sync_engine])


@asynccontextmanager
async def lifespan(api: FastAPI) -> AsyncIterator[None]:
    """Startup before `yield`, shutdown after it."""
    yield  # the app serves requests while we're paused here
    await close_queue()  # Phase 4: the Redis connection of the job queue, if one was opened
    await engine.dispose()
    shutdown_tracing()  # Phase 8: send the last spans


app = FastAPI(
    lifespan=lifespan,
    title=settings.app_name,
    version=settings.app_version,
    description=(
        "Async FastAPI + PostGIS backend for the RoamReady travel-guide apps (Android and iOS): "
        "accounts and settings, and the shared travel catalog (cities and places with real "
        "coordinates) with HTTP caching. Later phases add nearby search, offline sync of saved "
        "places and itineraries, shared trips, route planning, offline city packs and "
        "OpenStreetMap ingestion."
    ),
)

register_exception_handlers(app)
app.middleware("http")(request_context_middleware)
app.include_router(health.router)
app.include_router(api_router, prefix=settings.api_v1_prefix)
# Phase 6: the pack files, outside /api/v1 (static files: nginx serves them in Phase 8).
app.include_router(packs.files_router)
# Phase 8: a SERVER span per request (no-op when tracing is off). Added last,
# so it wraps everything, our request middleware included.
instrument_app(app)

# EC2, behind https://<domain>/<app>/: Swagger's Authorize posts to the login
# URL under that prefix, not the site's root (app/core/openapi_paths.py).
from app.core.openapi_paths import serve_openapi_with_prefix  # noqa: E402

serve_openapi_with_prefix(app)
