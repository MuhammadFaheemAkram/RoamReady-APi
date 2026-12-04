"""
The resilient HTTP client (Phase 7), sabotaged on purpose: a 429 storm,
timeouts, dropped connections, a server that asks for an hour's pause, a
service that stays down long enough to open the circuit.

No test touches the network (respx answers) or really waits (FakeTime's
sleep only moves a fake clock and records the delay).
"""

import asyncio
import random
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
import respx
from hypothesis import given
from hypothesis import strategies as st

from app.core.resilient_http import (
    CircuitBreaker,
    CircuitOpenError,
    ClientGate,
    ResilientClient,
    RetryLaterError,
    RetryPolicy,
    UpstreamError,
    backoff_delay,
    parse_retry_after,
)
from tests.osm_support import FakeTime

URL = "https://overpass.example/api/interpreter"
WALL_CLOCK = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
POLICY = RetryPolicy(max_attempts=4, base_delay_seconds=2, max_delay_seconds=60, max_retry_after_seconds=120)


def make_client(http: httpx.AsyncClient, fake: FakeTime, threshold: int = 5, min_interval: float = 0) -> ResilientClient:
    gate = ClientGate(
        breaker=CircuitBreaker(failure_threshold=threshold, cooldown_seconds=300, now=fake.now),
        min_interval_seconds=min_interval,
    )
    return ResilientClient(
        http, gate, POLICY, sleep=fake.sleep, now=fake.now, wall_clock=lambda: WALL_CLOCK, rng=random.Random(7)
    )


@pytest.fixture
def fake() -> FakeTime:
    return FakeTime()


@pytest.fixture
async def mocked():
    with respx.mock(assert_all_called=False) as router:
        async with httpx.AsyncClient() as http:
            yield router, http


# ------------------------------------------------------------------ retries


async def test_success_needs_one_request(mocked, fake):
    router, http = mocked
    route = router.post(URL).respond(200, json={"elements": []})
    client = make_client(http, fake)
    response = await client.request("POST", URL)
    assert response.status_code == 200
    assert route.call_count == 1 and fake.sleeps == [] and client.stats.retries == 0


async def test_a_429_storm_honours_retry_after(mocked, fake):
    router, http = mocked
    storm = [httpx.Response(429, headers={"Retry-After": "30"})] * 3
    route = router.post(URL).mock(side_effect=storm + [httpx.Response(200, json={"elements": []})])
    client = make_client(http, fake)
    response = await client.request("POST", URL)
    assert response.status_code == 200
    assert route.call_count == 4
    # The backoff ceiling is 2, 4, 8 s: the server's 30 s wins every time.
    assert fake.sleeps == [30, 30, 30]
    assert client.stats.retries == 3


async def test_a_429_storm_that_never_ends(mocked, fake):
    router, http = mocked
    route = router.post(URL).respond(429, headers={"Retry-After": "5"})
    client = make_client(http, fake)
    with pytest.raises(UpstreamError) as caught:
        await client.request("POST", URL)
    assert "HTTP 429, 4 attempt(s)" in str(caught.value)
    assert route.call_count == 4 and len(fake.sleeps) == 3


async def test_retry_after_too_long_is_not_waited_for(mocked, fake):
    router, http = mocked
    route = router.post(URL).respond(429, headers={"Retry-After": "3600"})
    client = make_client(http, fake)
    with pytest.raises(RetryLaterError) as caught:
        await client.request("POST", URL)
    assert caught.value.retry_after_seconds == 3600
    assert route.call_count == 1 and fake.sleeps == []  # a worker is never blocked for an hour


async def test_retry_after_as_an_http_date(mocked, fake):
    router, http = mocked
    when = format_datetime(WALL_CLOCK + timedelta(seconds=45), usegmt=True)
    router.post(URL).mock(side_effect=[httpx.Response(503, headers={"Retry-After": when}), httpx.Response(200, json={})])
    client = make_client(http, fake)
    await client.request("POST", URL)
    assert fake.sleeps == [45]


async def test_timeouts_back_off_with_full_jitter(mocked, fake):
    router, http = mocked
    timeouts = [httpx.ReadTimeout("slow"), httpx.ReadTimeout("slow"), httpx.ConnectError("refused")]
    route = router.post(URL).mock(side_effect=timeouts + [httpx.Response(200, json={})])
    client = make_client(http, fake)
    response = await client.request("POST", URL)
    assert response.status_code == 200 and route.call_count == 4
    # Each wait is random, but never above its exponential ceiling: 2, 4, 8 s.
    assert len(fake.sleeps) == 3
    for delay, ceiling in zip(fake.sleeps, [2, 4, 8]):
        assert 0 <= delay <= ceiling
    assert len(set(fake.sleeps)) == 3  # jitter: not the same pause each time


async def test_a_client_error_is_not_retried(mocked, fake):
    router, http = mocked
    route = router.post(URL).respond(400, text="syntax error in the query")
    client = make_client(http, fake)
    with pytest.raises(UpstreamError) as caught:
        await client.request("POST", URL)
    assert caught.value.status_code == 400
    assert route.call_count == 1 and fake.sleeps == []
    assert client.gate.breaker.failures == 0  # the service is up: our request is wrong


# ------------------------------------------------------------------ the circuit breaker


async def test_the_circuit_opens_and_fails_fast(mocked, fake):
    router, http = mocked
    route = router.post(URL).respond(504)
    client = make_client(http, fake, threshold=3)
    with pytest.raises(CircuitOpenError):
        await client.request("POST", URL)  # 3 failures open it: the 4th attempt never goes out
    assert route.call_count == 3
    assert client.gate.breaker.state == CircuitBreaker.OPEN

    # The next job, a minute later: refused at once, no request at all.
    fake.moment = fake.moment + 60
    with pytest.raises(CircuitOpenError) as caught:
        await client.request("POST", URL)
    assert route.call_count == 3
    assert 200 < caught.value.retry_after_seconds <= 300


async def test_after_the_cooldown_one_trial_decides(mocked, fake):
    router, http = mocked
    route = router.post(URL).respond(504)
    client = make_client(http, fake, threshold=3)
    with pytest.raises(CircuitOpenError):
        await client.request("POST", URL)

    # Cooldown over, still down: the ONE trial fails and the circuit opens again.
    fake.moment = fake.moment + 301
    with pytest.raises(CircuitOpenError):
        await client.request("POST", URL)
    assert route.call_count == 4
    assert client.gate.breaker.state == CircuitBreaker.OPEN

    # Cooldown over, back up: the trial succeeds and closes it.
    fake.moment = fake.moment + 301
    route.respond(200, json={})
    assert (await client.request("POST", URL)).status_code == 200
    assert client.gate.breaker.state == CircuitBreaker.CLOSED and client.gate.breaker.failures == 0


# ------------------------------------------------------------------ politeness


async def test_requests_are_spaced_out(mocked, fake):
    router, http = mocked
    router.post(URL).respond(200, json={})
    client = make_client(http, fake, min_interval=1.0)
    await client.request("POST", URL)
    await client.request("POST", URL)  # at the same (fake) moment: must wait
    assert fake.sleeps == [1.0]


class CountingTransport(httpx.AsyncBaseTransport):
    """Answers 200 after yielding to the event loop, counting requests in flight."""

    def __init__(self):
        self.in_flight = 0
        self.most_in_flight = 0

    async def handle_async_request(self, request):
        self.in_flight = self.in_flight + 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        for _ in range(5):
            await asyncio.sleep(0)
        self.in_flight = self.in_flight - 1
        return httpx.Response(200, json={})


async def test_one_request_at_a_time(fake):
    transport = CountingTransport()
    gate = ClientGate(min_interval_seconds=0)
    async with httpx.AsyncClient(transport=transport) as http:
        clients = [ResilientClient(http, gate, POLICY, sleep=fake.sleep, now=fake.now) for _ in range(4)]
        await asyncio.gather(*(client.request("POST", URL) for client in clients))
    assert transport.most_in_flight == 1  # four jobs, one shared gate, never two at once


# ------------------------------------------------------------------ the pure parts


@given(
    attempt=st.integers(min_value=1, max_value=20),
    seed=st.integers(min_value=0, max_value=10_000),
    retry_after=st.none() | st.floats(min_value=0, max_value=120),
)
def test_backoff_properties(attempt, seed, retry_after):
    delay = backoff_delay(attempt, POLICY, random.Random(seed), retry_after)
    ceiling = min(POLICY.max_delay_seconds, POLICY.base_delay_seconds * 2 ** (attempt - 1))
    assert delay >= 0
    if retry_after is None:
        assert delay <= ceiling
    else:
        assert delay >= retry_after  # never sooner than the server asked
        assert delay <= max(ceiling, retry_after)


def test_parse_retry_after():
    assert parse_retry_after("30", WALL_CLOCK) == 30
    assert parse_retry_after(" 7 ", WALL_CLOCK) == 7
    assert parse_retry_after(format_datetime(WALL_CLOCK - timedelta(minutes=1), usegmt=True), WALL_CLOCK) == 0
    assert parse_retry_after("soon", WALL_CLOCK) is None
    assert parse_retry_after(None, WALL_CLOCK) is None
