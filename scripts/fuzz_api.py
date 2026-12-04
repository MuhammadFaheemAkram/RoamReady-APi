"""
FUZZ EVERY ENDPOINT FROM THE OPENAPI SCHEMA, WITH SCHEMATHESIS (Phase 8,
from DevJourney's).

    .venv/bin/python -m scripts.fuzz_api                  # every operation, 30 examples each
    .venv/bin/python -m scripts.fuzz_api --examples 200   # longer
    .venv/bin/python -m scripts.fuzz_api --seed 8010      # repeat a run

WHAT FUZZING ADDS TO THE TESTS
The tests check what we THOUGHT of. Schemathesis reads /openapi.json (the
schema FastAPI writes from the code) and generates hundreds of requests per
endpoint: valid ones, edge cases (empty strings, huge numbers, \\u0000, odd
Unicode, latitudes of 1e308, wrong types, missing fields), then checks
every answer:

    not_a_server_error            never a 500
    status_code_conformance       only status codes the schema lists
    response_schema_conformance   the body matches the documented model
    content_type_conformance      the documented Content-Type
    negative_data_rejection       invalid input -> 4xx, never 2xx
    positive_data_acceptance      valid input is not rejected as malformed
    ignored_auth                  an endpoint that needs a token refuses requests without one
    ... (`st run --help` lists them all)

Android analogy: a monkey test (adb shell monkey), but aimed: it knows the
shape of every request from the schema.

HOW IT RUNS (nothing touches your dev data, and nothing calls OpenStreetMap)
  1. fresh tables in the TEST database + the catalog + its packs (in
     var/fuzz/packs) + an ADMIN account, so every endpoint is reachable
     (traveller endpoints too: an admin is a traveller as well)
  2. the API on 127.0.0.1:8019 against them (uvicorn, a subprocess), with
     rate limits OFF (thousands of requests a minute: a 429 isn't what we're
     looking for), Redis db 12 (no worker reads it) and OSM_PROVIDER=fake
  3. `st run` with the admin's token; the reports land in var/fuzz/
  4. the API is stopped; the exit code is Schemathesis' (0 = nothing found)

THE BASELINE (scripts/fuzz_baseline.json): failures we READ and accepted.
Schemathesis only knows the schema, not the business rules, so some
"schema-valid request rejected" findings are the API being right (a made-up
If-Match is a 412, a made-up paging cursor is a 400...). docs/PHASE_8_SUMMARY.md
lists each one and why. Listed there, they don't fail the run; ANYTHING new
still does. Add to it with --update-baseline, and only after reading every
new failure.

Not fuzzed: POST /me/deletion (it would delete the account doing the fuzzing:
every request after it would be a 401). tests/test_account_deletion.py
covers it.
"""

import argparse
import asyncio
import os
import subprocess
import sys
import time
import urllib.request

import httpx

from app.core.config import PROJECT_ROOT, settings

PORT = 8019
BASE = f"http://127.0.0.1:{PORT}"
ADMIN_EMAIL = "fuzz-admin@example.com"
ADMIN_PASSWORD = "fuzz-password-123"  # a throwaway account in the TEST database only
BASELINE = PROJECT_ROOT / "scripts" / "fuzz_baseline.json"
REPORT_DIR = PROJECT_ROOT / "var" / "fuzz"
PACK_DIR = REPORT_DIR / "packs"


async def prepare_database() -> None:
    """Fresh tables + catalog + packs, like the test suite (create_all from the models)."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.core.database import create_db_engine
    from app.domain.content import load_content
    from app.models import Base
    from app.services.catalog_import import import_content
    from app.services.pack_builder import build_all_packs

    settings.pack_dir = PACK_DIR  # never the dev packs in var/packs
    engine = create_db_engine(settings.test_database_url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(bind=engine, expire_on_commit=False)() as db:
        await import_content(db, load_content(PROJECT_ROOT / "content"))
        await build_all_packs(db)
    await engine.dispose()


async def make_admin_token() -> str:
    from sqlalchemy import text

    from app.core.database import create_db_engine

    async with httpx.AsyncClient(base_url=BASE) as client:
        response = await client.post(
            "/api/v1/auth/register", json={"email": ADMIN_EMAIL, "name": "Fuzz Admin", "password": ADMIN_PASSWORD}
        )
        response.raise_for_status()
        engine = create_db_engine(settings.test_database_url)
        async with engine.begin() as connection:
            await connection.execute(text("UPDATE users SET role = 'ADMIN' WHERE email = :email"), {"email": ADMIN_EMAIL})
        await engine.dispose()
        response = await client.post("/api/v1/auth/login", data={"username": ADMIN_EMAIL, "password": ADMIN_PASSWORD})
        response.raise_for_status()
        return response.json()["access_token"]


def wait_until_ready(server: subprocess.Popen) -> None:
    for _ in range(100):
        if server.poll() is not None:
            raise SystemExit("The API didn't start; see its output above.")
        try:
            urllib.request.urlopen(f"{BASE}/ready", timeout=1)
            return
        except OSError:
            time.sleep(0.2)
    raise SystemExit("The API didn't become ready in 20 s.")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--examples", type=int, default=30, help="examples per operation (fuzzing phase)")
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help=f"add this run's failures to {BASELINE.name} (only after reading each one: see the docstring)",
    )
    args = parser.parse_args()

    if settings.test_database_url is None or settings.test_database_url == settings.database_url:
        raise SystemExit("Set TEST_DATABASE_URL (a separate database): this script empties it.")
    asyncio.run(prepare_database())

    environment = dict(os.environ)
    environment.update(
        {
            "DATABASE_URL": settings.test_database_url,
            "REDIS_URL": "redis://localhost:6379/12",
            "RATE_LIMIT_ENABLED": "false",
            "PUSH_PROVIDER": "log",
            "OSM_PROVIDER": "fake",
            "PACK_DIR": str(PACK_DIR),
            "OTEL_ENABLED": "false",
            "LOG_LEVEL": "WARNING",  # only problems; Schemathesis prints the rest
        }
    )
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=PROJECT_ROOT,
        env=environment,
    )
    try:
        wait_until_ready(server)
        token = asyncio.run(make_admin_token())
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        command = [
            str(PROJECT_ROOT / ".venv" / "bin" / "st"), "run", f"{BASE}/openapi.json",
            "--header", f"Authorization: Bearer {token}",
            "--checks", "all",
            "--max-examples", str(args.examples),
            "--workers", str(args.workers),
            "--exclude-path", "/api/v1/me/deletion",
            "--report", "junit,har",
            "--report-dir", str(REPORT_DIR),
            "--output-truncate", "true",
            "--no-color",
        ]
        if args.seed is not None:
            command.extend(["--seed", str(args.seed)])
        if BASELINE.exists() or args.update_baseline:
            command.extend(["--baseline", str(BASELINE)])
        if args.update_baseline:
            command.append("--baseline-update")
        # The token is printed nowhere: Schemathesis masks Authorization by default.
        return subprocess.call(command, cwd=PROJECT_ROOT)
    finally:
        server.terminate()
        server.wait(timeout=15)


if __name__ == "__main__":
    sys.exit(main())
