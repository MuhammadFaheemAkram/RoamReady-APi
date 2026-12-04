"""
Application settings, loaded from environment variables or the `.env` file.
(Carried over from DevJourney; settings for later phases arrive with them.)

Android analogy: BuildConfig / local.properties. Values that change per
environment (dev, test, production) live here, never hard-coded in the code.
"""

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# app/core/config.py -> go up 3 levels to reach the project root.
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


class Settings(BaseSettings):
    """Each attribute is read from the env variable with the same (upper-case) name."""

    app_name: str = "RoamReady API"
    app_version: str = "0.8.0"  # the phase: shown in /docs and on every trace

    # Log every SQL statement. Turn on while learning to SEE what the ORM sends.
    sql_echo: bool = False

    # Required (no default): the app refuses to start without it.
    # postgresql+asyncpg://... = PostgreSQL through the ASYNC driver.
    # The database needs the PostGIS extension (README, "Setup").
    database_url: str

    # Only needed by the test suite.
    test_database_url: str | None = None

    # Connection pool: in an async app, THE limit on concurrent database work
    # (see app/core/database.py).
    db_pool_size: int = 10
    db_max_overflow: int = 10
    # How long a request may WAIT for a free connection before giving up (503).
    db_pool_timeout_seconds: float = 10

    # All business endpoints live under this prefix, e.g. /api/v1/cities.
    api_v1_prefix: str = "/api/v1"

    # --- Authentication (as in every earlier project) ---------------------
    # Signs the access tokens. Required, at least 32 characters.
    jwt_secret_key: str = Field(min_length=32)
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 30

    # How many Argon2 hashes may run at the same time (Evently Phase 2's
    # measurement: about CPU cores / 4).
    password_hash_concurrency: int = Field(default=2, ge=1)

    # Used by scripts/seed_demo_data.py: every seeded account logs in with it.
    demo_user_password: str | None = None

    # --- Rate limits, requests per minute (Evently Phase 7) -----------------
    rate_limit_enabled: bool = True
    login_limit_per_ip_per_minute: int = Field(default=20, ge=1)
    login_limit_per_email_per_minute: int = Field(default=5, ge=1)
    register_limit_per_ip_per_minute: int = Field(default=10, ge=1)
    # Phase 2: nearby, locate and search are public (no login) and cost a
    # real query each, so they're limited per IP address. The apps call them
    # when the map moves or the user pauses typing: 120 a minute is plenty
    # for a person and still stops a script from scraping the whole map.
    geo_limit_per_ip_per_minute: int = Field(default=120, ge=1)

    # --- The catalog -----------------------------------------------------------
    # How long a phone or a CDN may reuse a catalog answer WITHOUT asking
    # again (Cache-Control: max-age). After that it asks with If-None-Match
    # and usually gets a tiny 304. See app/core/http_cache.py.
    catalog_max_age_seconds: int = Field(default=300, ge=0)

    # --- Phase 4: shared trips, the worker and push ---------------------------
    # Redis: arq's job queue. db 6 is RoamReady's (the tests use 14), so the
    # other backends' queues on the same Redis never mix with ours.
    redis_url: str = "redis://localhost:6379/6"
    worker_max_jobs: int = Field(default=10, ge=1)  # jobs ONE worker process runs at the same time
    worker_shutdown_wait_seconds: int = Field(default=20, ge=1)

    # "log": every push goes to the server log (development, no Firebase project).
    # "fcm": Firebase Cloud Messaging, with the service-account key below.
    push_provider: str = Field(default="log", pattern="^(log|fcm)$")
    # The service-account JSON from the Firebase console (keep it in secrets/,
    # which is gitignored). Only read when PUSH_PROVIDER=fcm.
    firebase_credentials_file: str | None = None

    # Collaborator edits are COALESCED: at most one "Ali changed Lisbon
    # weekend" push per trip per window (app/jobs/trip_jobs.py).
    trip_push_window_seconds: int = Field(default=300, ge=10)

    # The page the invite link opens. The apps register the roamready://
    # scheme (no universal links: those need a real domain, docs/ROADMAP.md).
    invite_link_base: str = "roamready://invite/"

    # --- Phase 6: offline city packs ------------------------------------------
    # Where the built packs live (git-ignored). One file per city per content:
    # lisbon.<hash>.json.gz. Phase 8's nginx serves this folder directly.
    pack_dir: Path = PROJECT_ROOT / "var" / "packs"
    # What a pack's URL starts with. Relative = this server. A CDN in front of
    # it would set e.g. "https://cdn.roamready.app/packs/".
    pack_url_prefix: str = "/static/packs/"
    # The manifest changes whenever a pack does: phones may reuse it this long.
    manifest_max_age_seconds: int = Field(default=60, ge=0)
    # Old packs stay downloadable this long after a newer one replaces them:
    # a phone that read the previous manifest can still finish its download.
    pack_keep_days: int = Field(default=7, ge=1)

    # --- Phase 7: places from OpenStreetMap -------------------------------------
    # "overpass" calls the real Overpass API (from the worker); "fake" finds
    # nothing (offline development). Tests always inject their own source.
    osm_provider: str = Field(default="overpass", pattern="^(overpass|fake)$")
    overpass_url: str = "https://overpass-api.de/api/interpreter"
    # Generic on purpose: no name, e-mail or machine details go to a third party.
    http_user_agent: str = "RoamReady/0.8 (travel guide learning project)"
    # The query: at most this many elements, and Overpass's own time limit.
    osm_query_limit: int = Field(default=1000, ge=1, le=5000)
    osm_query_timeout_seconds: int = Field(default=90, ge=10, le=600)
    # Candidates kept per run: the most notable ones (app/domain/osm.py).
    osm_max_candidates: int = Field(default=150, ge=1, le=1000)
    # Politeness and the circuit breaker (app/core/resilient_http.py).
    osm_min_interval_seconds: float = Field(default=1.0, ge=0)
    osm_circuit_failures: int = Field(default=5, ge=1)
    osm_circuit_cooldown_seconds: float = Field(default=300.0, ge=1)
    # "A duplicate": pg_trgm similarity of the names >= this, within osm duplicate radius (150 m).
    osm_duplicate_similarity: float = Field(default=0.5, gt=0, le=1)
    # A RUNNING run whose heartbeat is older than this belongs to a dead worker.
    import_lease_seconds: int = Field(default=600, ge=30)

    # Logging: LOG_JSON=true for servers (one JSON object per line).
    log_level: str = "INFO"
    log_json: bool = False

    # Phase 8: OpenTelemetry tracing (app/core/tracing.py). Off by default;
    # docker-compose.yml turns it on and sends the spans to Jaeger.
    otel_enabled: bool = False
    otel_exporter_endpoint: str = "http://localhost:4318"
    otel_sample_ratio: float = Field(default=1.0, ge=0, le=1)  # 0.1 = keep one trace in ten
    # Read by docker-compose.yml (the Compose database's password), never by
    # the app. Declared so the settings accept it in .env (unknown variables
    # are refused: that catches typos like JWT_SECRET_KY).
    postgres_password: str | None = None

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
    )


# One shared instance: `from app.core.config import settings`
settings = Settings()
