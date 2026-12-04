"""
Shared test setup (pytest fixtures), carried over from DevJourney.

  - a SEPARATE test database (TEST_DATABASE_URL), never your real data
  - PostGIS switched on in it, then tables created once from the models,
    emptied after every test
  - the app's get_db dependency swapped for one using the test database
  - httpx.AsyncClient sends requests straight into the app on the TEST's
    event loop, so tests can fire requests AT THE SAME TIME (asyncio.gather)
  - `frozen_clock`: every test runs at 2026-12-04 12:00:30 UTC unless it
    moves the clock (frozen_clock.set("...")); the rate limiter reads the
    same clock, so no test straddles the turn of a minute

Clients:
  client          anonymous
  user_client     sara@example.com
  other_client    omar@example.com
  third_client    ali@example.com (Phase 4: a trip needs three people to test roles)
  query_counter   counts SQL statements
  imported        imports the real content/ files (catalog version 1)

Phase 4 (autouse: no test ever reaches Redis or Firebase):
  recorded_jobs   every queue.enqueue() is recorded instead of sent to Redis
  push_sender     every push goes to a FakePushSender (can fake dead tokens, FCM down)
  worker_ctx      what the arq worker passes a job: run jobs directly in a test
"""

import asyncio
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import PROJECT_ROOT, settings

import app.core.clock as clock_module  # noqa: E402
import app.core.push as push_module  # noqa: E402
import app.core.queue as queue_module  # noqa: E402
from app.core.database import create_db_engine, get_db  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.domain.content import Content, load_content  # noqa: E402
from app.integrations.overpass import new_gate  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Base, User, UserRole, UserSettings  # noqa: E402

if settings.test_database_url is None:
    raise RuntimeError("Set TEST_DATABASE_URL in .env before running the tests.")

test_engine = create_db_engine(settings.test_database_url)
TestSessionLocal = async_sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)

TEST_PASSWORD = "a-long-test-password"
_test_password_hash: str | None = None

API = "/api/v1"
CONTENT_DIR = PROJECT_ROOT / "content"

# Read and checked once per run (the files don't change during a test run).
_real_content: Content | None = None


def real_content() -> Content:
    global _real_content
    if _real_content is None:
        _real_content = load_content(CONTENT_DIR)
    return _real_content


async def shared_password_hash() -> str:
    global _test_password_hash
    if _test_password_hash is None:
        _test_password_hash = await hash_password(TEST_PASSWORD)
    return _test_password_hash


@pytest.fixture(scope="session", autouse=True)
async def create_test_tables():
    """
    Once per test run: fresh tables built from the models (sync DDL via run_sync).

    PostGIS must exist BEFORE create_all: the location columns are of type
    geography. Creating an extension needs superuser rights, so the README's
    setup creates it in roamready_test_db once; here we only check it's there.
    """
    async with test_engine.begin() as connection:
        installed = await connection.scalar(text("SELECT count(*) FROM pg_extension WHERE extname = 'postgis'"))
        if installed == 0:
            raise RuntimeError("PostGIS is missing in the test database: see README, Setup (CREATE EXTENSION postgis).")
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
    await test_engine.dispose()


class FrozenClock:
    """Replaces app.core.clock.utc_now with a fixed instant that a test can move."""

    def __init__(self, instant: datetime):
        self.instant = instant

    def set(self, iso: str) -> None:
        self.instant = datetime.fromisoformat(iso)
        assert self.instant.tzinfo is not None, "give the instant an offset or Z"

    def now(self) -> datetime:
        return self.instant


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch) -> FrozenClock:
    """30 seconds into a minute: the rate limiter's window never flips during a test."""
    frozen = FrozenClock(datetime(2026, 12, 4, 12, 0, 30, tzinfo=UTC))
    monkeypatch.setattr(clock_module, "utc_now", frozen.now)
    return frozen


@pytest.fixture(autouse=True)
async def clean_tables():
    """After every test: remove all rows."""
    yield
    async with test_engine.begin() as connection:
        await connection.execute(
            text(
                "TRUNCATE users, user_settings, refresh_tokens, devices, rate_limit_counters, "
                "places, cities, catalog_state, saved_places, trips, trip_stops, change_log, sync_operations, "
                "trip_members, trip_invites, trip_activity, trip_reminders, city_packs, catalog_audit, "
                "import_runs, place_candidates RESTART IDENTITY CASCADE"
            )
        )


# The real enqueue, kept for the one test that checks "Redis is down" (test_trip_push.py).
REAL_ENQUEUE = queue_module.enqueue


class RecordedJobs:
    """Stands in for app.core.queue.enqueue: remembers (function, args, job_id, defer) and says "queued"."""

    def __init__(self):
        self.jobs: list[tuple[str, tuple, str, float]] = []

    async def enqueue(self, function: str, *args: object, job_id: str, defer_seconds: float = 0) -> bool:
        self.jobs.append((function, args, job_id, defer_seconds))
        return True

    def job_ids(self) -> list[str]:
        ids = []
        for job in self.jobs:
            ids.append(job[2])
        return ids

    def unique_ids(self) -> set[str]:
        """What Redis would really hold: arq ignores a job id it already has."""
        return set(self.job_ids())


@pytest.fixture(autouse=True)
def recorded_jobs(monkeypatch) -> RecordedJobs:
    recorder = RecordedJobs()
    monkeypatch.setattr(queue_module, "enqueue", recorder.enqueue)
    return recorder


class FakePushSender:
    """
    Stands in for FCM. Records every message; `dead_tokens` answer
    UNREGISTERED, and `temporarily_down = True` makes every send a retryable failure.
    """

    def __init__(self):
        self.sent: list = []
        self.dead_tokens: set[str] = set()
        self.temporarily_down = False
        self.calls = 0

    async def send(self, messages):
        from app.core.push import PushResult

        self.calls = self.calls + 1
        results = []
        for message in messages:
            if message.token in self.dead_tokens:
                results.append(PushResult(token=message.token, ok=False, dead_token=True, error="UnregisteredError"))
            elif self.temporarily_down:
                results.append(PushResult(token=message.token, ok=False, retry=True, error="UnavailableError"))
            else:
                self.sent.append(message)
                results.append(PushResult(token=message.token, ok=True))
        return results

    def bodies(self) -> list[str]:
        bodies = []
        for message in self.sent:
            bodies.append(message.body)
        return bodies


@pytest.fixture(autouse=True)
def push_sender(monkeypatch) -> FakePushSender:
    import app.services.push_delivery as delivery_module

    sender = FakePushSender()
    monkeypatch.setattr(push_module, "_sender", sender)
    monkeypatch.setattr(delivery_module, "RETRY_DELAY_SECONDS", 0)
    return sender


@pytest.fixture
def worker_ctx(push_sender) -> dict:
    """The ctx arq gives a job, pointed at the test database and the fake sender."""
    # Phase 7: a fresh Overpass gate per test (tests set ctx["places_source"] to a fake).
    return {"sessions": TestSessionLocal, "push": push_sender, "osm_gate": new_gate()}


async def override_get_db():
    """Same as app.core.database.get_db, but connected to the TEST database."""
    async with TestSessionLocal() as session:
        yield session


def make_client(headers: dict | None = None) -> AsyncClient:
    """
    Calls the app in memory. raise_app_exceptions=False: when the app crashes,
    give us the 500 response (as a real client would get).
    """
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    return AsyncClient(transport=transport, base_url="http://test", headers=headers)


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = override_get_db
    async with make_client() as test_client:
        yield test_client
    app.dependency_overrides.clear()


async def create_user(email: str, name: str = "Test User", role: UserRole = UserRole.TRAVELLER) -> User:
    """Insert a user AND their settings row directly, with TEST_PASSWORD."""
    async with TestSessionLocal() as session:
        user = User(email=email, name=name, hashed_password=await shared_password_hash(), role=role)
        session.add(user)
        await session.flush()
        session.add(UserSettings(user_id=user.id))
        await session.commit()
        return user


async def login(client: AsyncClient, email: str, installation_id: str | None = None) -> dict:
    """Log in through the API; returns the token response."""
    headers = {}
    if installation_id is not None:
        headers["X-Installation-ID"] = installation_id
    response = await client.post(
        f"{API}/auth/login", data={"username": email, "password": TEST_PASSWORD}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


def bearer(tokens: dict) -> dict:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


@pytest.fixture
async def user_client(client):
    """Sara."""
    await create_user("sara@example.com", name="Sara Ahmed")
    tokens = await login(client, "sara@example.com")
    async with make_client(bearer(tokens)) as logged_in:
        yield logged_in


@pytest.fixture
async def other_client(client):
    """Omar, a second account."""
    await create_user("omar@example.com", name="Omar Khan")
    tokens = await login(client, "omar@example.com")
    async with make_client(bearer(tokens)) as logged_in:
        yield logged_in


@pytest.fixture
async def third_client(client):
    """Ali, a third account."""
    await create_user("ali@example.com", name="Ali Raza")
    tokens = await login(client, "ali@example.com")
    async with make_client(bearer(tokens)) as logged_in:
        yield logged_in


@pytest.fixture
async def editor_client(client):
    """Eva, an EDITOR (Phase 6: the admin catalog)."""
    await create_user("eva@example.com", name="Eva Editor", role=UserRole.EDITOR)
    tokens = await login(client, "eva@example.com")
    async with make_client(bearer(tokens)) as logged_in:
        yield logged_in


@pytest.fixture
async def admin_client(client):
    """Adam, an ADMIN (Phase 7: starts OpenStreetMap imports)."""
    await create_user("adam@example.com", name="Adam Admin", role=UserRole.ADMIN)
    tokens = await login(client, "adam@example.com")
    async with make_client(bearer(tokens)) as logged_in:
        yield logged_in


@pytest.fixture(autouse=True)
def pack_dir(tmp_path, monkeypatch):
    """Phase 6: every test builds its packs in its own temporary folder, never in var/packs."""
    folder = tmp_path / "packs"
    monkeypatch.setattr(settings, "pack_dir", folder)
    return folder


async def import_catalog(content: Content | None = None):
    """Import `content` (default: the real content/ files) into the test database."""
    from app.services.catalog_import import import_content

    if content is None:
        content = real_content()
    async with TestSessionLocal() as session:
        return await import_content(session, content)


@pytest.fixture
async def imported():
    """The real catalog (8 cities, 29 places), imported as catalog version 1."""
    result = await import_catalog()
    assert result.catalog_version == 1
    return result


async def warm_up_pool(connections: int) -> None:
    """
    Open `connections` connections AT THE SAME TIME (pg_sleep makes them
    overlap); the pool keeps them. Race tests need this: on a cold pool each
    request first spends ~30 ms opening a connection, which spreads
    "simultaneous" requests apart so they never actually collide
    (ConnectHub's Phase 1 and 3 lesson).
    """

    async def hold_one():
        async with TestSessionLocal() as session:
            await session.execute(text("SELECT pg_sleep(0.05)"))

    tasks = []
    for _ in range(connections):
        tasks.append(hold_one())
    await asyncio.gather(*tasks)


class QueryCounter:
    """Counts the SQL statements sent to the test database."""

    def __init__(self):
        self.count = 0
        self.statements: list[str] = []

    def __call__(self, conn, cursor, statement, parameters, context, executemany):
        self.count = self.count + 1
        self.statements.append(statement)


@pytest.fixture
def query_counter():
    """
    Hooks SQLAlchemy's before_cursor_execute event on the test engine:

        query_counter.count = 0
        await client.get(...)
        assert query_counter.count == 1
    """
    from sqlalchemy import event

    counter = QueryCounter()
    event.listen(test_engine.sync_engine, "before_cursor_execute", counter)
    yield counter
    event.remove(test_engine.sync_engine, "before_cursor_execute", counter)


@pytest.fixture
async def db():
    """A session on the test database, for tests that look at rows directly."""
    async with TestSessionLocal() as session:
        yield session
