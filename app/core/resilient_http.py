"""
A RESILIENT HTTP CLIENT for calling someone else's API (Phase 7: Overpass,
OpenStreetMap's query service).

Calling a third party is different from calling our own database: it is
slow, shared with the whole world, sometimes down, and it may tell us to
go away (429). A polite, robust client does six things:

  1. TIMEOUTS. Never wait forever: connect 10 s, read 90 s (an Overpass
     query of a big city takes ~45 s).
  2. RETRIES, only for what can get better: a timeout, a dropped connection,
     429 Too Many Requests, 500/502/503/504. A 400 (our query is wrong) or a
     404 won't fix itself: fail at once.
  3. EXPONENTIAL BACKOFF WITH FULL JITTER between attempts:
         delay = random(0, min(max_delay, base * 2^(attempt-1)))
     Exponential: each failure waits longer (1 s, 2 s, 4 s...), giving the
     service room to recover. Jitter: a random part, so a thousand clients
     that failed at the same moment don't all retry at the same moment
     (the "thundering herd"). backoff_delay() below, a pure function.
  4. RETRY-AFTER. When the server says how long to wait (429 / 503 with
     `Retry-After: 30`, or an HTTP date), we wait AT LEAST that long. If it
     asks for longer than max_retry_after, we don't block a worker for an
     hour: we stop and report RetryLaterError (the run fails; the weekly
     cron or an editor tries again later).
  5. A CIRCUIT BREAKER. After `failure_threshold` failures in a row, the
     circuit OPENS: for `cooldown_seconds` every call fails at once,
     without touching the network (CircuitOpenError). Then ONE trial call
     is let through (HALF_OPEN): success closes the circuit, failure opens
     it again. A service that is down gets a rest instead of a stream of
     doomed requests, and our jobs fail fast instead of hanging.
         CLOSED --N failures--> OPEN --cooldown--> HALF_OPEN --ok--> CLOSED
                                  ^                    |
                                  +------- fail -------+
  6. POLITENESS. One request at a time (an asyncio.Lock), and at least
     `min_interval_seconds` between the start of two requests. Overpass is
     a free, shared service with a usage policy; we behave like a good
     citizen. And a generic User-Agent: nothing about the person running it.

The state (the lock, the breaker, the last request time) lives in a
ClientGate, created ONCE per worker process (app/jobs/worker.py), so every
import job in that process shares it.

TESTABLE BY DESIGN. Time (`now`), waiting (`sleep`) and randomness (`rng`)
are passed in. Tests give a fake clock and a sleep that only RECORDS the
delays, so "a 429 storm with Retry-After: 30, four times" runs in
milliseconds and asserts the exact waits (tests/test_resilient_http.py).

Kotlin analogy: an OkHttp Interceptor doing retries + Resilience4j's
CircuitBreaker, with a TestDispatcher instead of real time.
"""

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

logger = logging.getLogger(__name__)

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


# ------------------------------------------------------------------ errors


class UpstreamError(Exception):
    """The other service failed, and retrying didn't (or can't) help."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class RetryLaterError(UpstreamError):
    """The server asked us to wait longer than we're willing to block a worker."""

    def __init__(self, message: str, retry_after_seconds: float, status_code: int | None = None):
        super().__init__(message, status_code)
        self.retry_after_seconds = retry_after_seconds


class CircuitOpenError(UpstreamError):
    """Too many recent failures: we're not even trying for a while."""

    def __init__(self, retry_after_seconds: float):
        super().__init__(f"circuit open: the service failed repeatedly; next try in {retry_after_seconds:.0f} s")
        self.retry_after_seconds = retry_after_seconds


# ------------------------------------------------------------------ the pure parts


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 4  # the first try + 3 retries
    base_delay_seconds: float = 2.0
    max_delay_seconds: float = 60.0
    max_retry_after_seconds: float = 120.0


def backoff_delay(attempt: int, policy: RetryPolicy, rng: random.Random, retry_after: float | None = None) -> float:
    """
    How long to wait after failed attempt number `attempt` (1, 2, 3...).
    Full jitter: anywhere between 0 and the exponential ceiling. With a
    Retry-After, never less than what the server asked for.
    """
    ceiling = min(policy.max_delay_seconds, policy.base_delay_seconds * (2 ** (attempt - 1)))
    delay = rng.uniform(0, ceiling)
    if retry_after is not None and retry_after > delay:
        delay = retry_after
    return delay


def parse_retry_after(value: str | None, now: datetime) -> float | None:
    """
    `Retry-After` is either seconds ("30") or an HTTP date ("Wed, 21 Oct
    2026 07:28:00 GMT"). Returns seconds from now (never negative), or None
    if the header is missing or unreadable.
    """
    if value is None:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - now).total_seconds())


class CircuitBreaker:
    """CLOSED -> OPEN -> HALF_OPEN -> CLOSED (see the module docstring). Not thread-safe: one event loop."""

    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"

    def __init__(self, failure_threshold: int = 5, cooldown_seconds: float = 300.0, now: Callable[[], float] = time.monotonic):
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self.now = now
        self.state = self.CLOSED
        self.failures = 0
        self.opened_at = 0.0

    def before_call(self) -> None:
        """Raises CircuitOpenError while open; after the cooldown, lets ONE trial through."""
        if self.state == self.OPEN:
            waited = self.now() - self.opened_at
            if waited < self.cooldown_seconds:
                raise CircuitOpenError(self.cooldown_seconds - waited)
            self.state = self.HALF_OPEN
            logger.info("Circuit half-open: trying one request")

    def record_success(self) -> None:
        if self.state != self.CLOSED:
            logger.info("Circuit closed again")
        self.state = self.CLOSED
        self.failures = 0

    def record_failure(self) -> None:
        self.failures = self.failures + 1
        if self.state == self.HALF_OPEN or self.failures >= self.failure_threshold:
            if self.state != self.OPEN:
                logger.warning("Circuit OPEN after %s failure(s): no requests for %.0f s", self.failures, self.cooldown_seconds)
            self.state = self.OPEN
            self.opened_at = self.now()


@dataclass
class ClientGate:
    """What every request to ONE service shares, in one process: one at a time, spacing, the breaker."""

    breaker: CircuitBreaker = field(default_factory=CircuitBreaker)
    min_interval_seconds: float = 1.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_request_at: float | None = None


@dataclass
class CallStats:
    """What one piece of work cost: shown in an import run's stats."""

    requests: int = 0
    retries: int = 0
    waited_seconds: float = 0.0


# ------------------------------------------------------------------ the client


class ResilientClient:
    def __init__(
        self,
        client: httpx.AsyncClient,
        gate: ClientGate,
        policy: RetryPolicy = RetryPolicy(),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        now: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        rng: random.Random | None = None,
    ):
        self.client = client
        self.gate = gate
        self.policy = policy
        self.sleep = sleep
        self.now = now
        self.wall_clock = wall_clock
        self.rng = rng or random.Random()
        self.stats = CallStats()

    async def _wait(self, seconds: float) -> None:
        if seconds <= 0:
            return
        self.stats.waited_seconds = self.stats.waited_seconds + seconds
        await self.sleep(seconds)

    async def _space_out(self) -> None:
        """Politeness: at least min_interval_seconds between the starts of two requests."""
        if self.gate.last_request_at is not None:
            since_last = self.now() - self.gate.last_request_at
            await self._wait(self.gate.min_interval_seconds - since_last)
        self.gate.last_request_at = self.now()

    async def request(self, method: str, url: str, **kwargs) -> httpx.Response:
        """
        One logical request, with every rule of the module docstring.
        Returns a 2xx/3xx response, or raises UpstreamError (or a subclass).
        """
        async with self.gate.lock:  # one request at a time, in this process
            attempt = 0
            while True:
                attempt = attempt + 1
                self.gate.breaker.before_call()  # CircuitOpenError while open
                await self._space_out()
                self.stats.requests = self.stats.requests + 1

                retry_after = None
                status_code = None
                try:
                    response = await self.client.request(method, url, **kwargs)
                except httpx.TimeoutException as error:
                    problem = f"timed out ({type(error).__name__})"
                except httpx.TransportError as error:
                    problem = f"connection failed ({type(error).__name__})"
                else:
                    status_code = response.status_code
                    if status_code < 400:
                        self.gate.breaker.record_success()
                        return response
                    if status_code not in RETRYABLE_STATUS:
                        # The service answered, so it is UP: this doesn't count
                        # against the breaker. Our request is the problem.
                        self.gate.breaker.record_success()
                        raise UpstreamError(f"HTTP {status_code}: {response.text[:200]}", status_code)
                    problem = f"HTTP {status_code}"
                    retry_after = parse_retry_after(response.headers.get("retry-after"), self.wall_clock())

                self.gate.breaker.record_failure()
                if attempt >= self.policy.max_attempts:
                    raise UpstreamError(f"{problem}, {attempt} attempt(s)", status_code)
                if retry_after is not None and retry_after > self.policy.max_retry_after_seconds:
                    raise RetryLaterError(
                        f"{problem}: the server asks us to wait {retry_after:.0f} s", retry_after, status_code
                    )
                delay = backoff_delay(attempt, self.policy, self.rng, retry_after)
                logger.warning("%s %s: %s; retry %s in %.1f s", method, url, problem, attempt, delay)
                self.stats.retries = self.stats.retries + 1
                await self._wait(delay)
