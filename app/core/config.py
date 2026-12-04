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
    app_version: str = "0.6.0"  # the phase: shown in /docs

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

    # Logging: LOG_JSON=true for servers (one JSON object per line).
    log_level: str = "INFO"
    log_json: bool = False

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
    )


# One shared instance: `from app.core.config import settings`
settings = Settings()
