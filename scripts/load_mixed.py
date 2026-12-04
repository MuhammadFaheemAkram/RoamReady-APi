"""
MIXED LOAD TEST (Phase 8): many travellers using the app at once, through
nginx, against the Docker Compose stack (two API replicas, the worker).
Ported from DevJourney's, with RoamReady's traffic.

    COMPOSE_RATE_LIMIT_ENABLED=false docker compose up -d
    DB=postgresql+asyncpg://roamready_api_user:<POSTGRES_PASSWORD>@127.0.0.1:5450/roamready_db
    python -m scripts.load_mixed --db-url $DB --users 300 --duration 60

(The per-IP limits must be off: 300 travellers from ONE address would be
one very busy phone. Real phones have their own addresses.)

1. SEEDS (once; reused next time): N travellers "load<n>@load.test" directly
   in the database. Access tokens are made with JWT_SECRET_KEY (no 300
   logins: those would test Argon2 and the login limit, not the app). Each
   traveller then creates a trip in one of their two cities through the
   REAL sync push, like a phone would.
2. RUNS each traveller as a loop with ~1 s of "reading time" between actions:
        14%  GET /cities (If-None-Match)       20%  GET /places/nearby?lat&lng (near a city)
        10%  GET /cities/{id}/places (I-N-M)    5%  GET /cities/locate?lat&lng
         5%  GET /places/{id}                   8%  GET /search?q=
        14%  GET /me/sync/pull?cursor=         12%  POST /me/sync/push (add / move / tick / remove a stop)
         9%  "Sync all": GET /packs/manifest (If-None-Match), then the pack FILE of
             each of my two cities whose sha256 changed (/static/packs/..., from nginx's disk)
         3%  GET /me/trips/{id}/route
3. PRINTS per action: count, p50 / p95 / p99, server errors, 429s, network
   errors; a 5-second timeline; and, from nginx's own log, THE PACK HIT RATE:
   how many pack, manifest and catalog requests nginx answered without the API.

--edit-at 20     an editor changes a Lisbon place 20 s in (the admin API):
                 the worker rebuilds Lisbon's pack, the manifest changes within
                 its 60 s max-age, and every phone that has Lisbon downloads
                 the new file. The realistic "content update" moment.
--restart-at 30  a ROLLING RESTART: stop and start API replica 1, wait until
                 it's healthy, then replica 2. The numbers show what travellers
                 notice (should be: nothing fails).
"""

import argparse
import asyncio
import random
import re
import subprocess
import time
import uuid
from collections import defaultdict
from datetime import UTC, datetime

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.security import create_access_token, hash_password
from app.domain.fractional_index import key_between

WORDS = ["tower", "museum", "belem", "sagrada", "park", "temple", "market", "louvre", "colosseum", "garden", "fado", "bridge"]
MIX = [
    ("cities", 14),
    ("city_places", 10),
    ("place", 5),
    ("nearby", 20),
    ("locate", 5),
    ("search", 8),
    ("pull", 14),
    ("push", 12),
    ("sync_all", 9),
    ("route", 3),
]
# Not chosen directly: a pack download happens inside "sync_all" when a sha changed.
ACTIONS = [name for name, _ in MIX] + ["pack_file"]
MAX_STOPS = 12  # cities have 3-4 places, so in practice: all of them


# ------------------------------------------------------------------ seeding
async def seed(db_url: str, count: int) -> tuple[list[str], str | None]:
    engine = create_async_engine(db_url)
    async with engine.begin() as connection:
        existing = list(
            (await connection.execute(text("SELECT id FROM users WHERE email LIKE 'load%@load.test' ORDER BY email"))).scalars()
        )
        if len(existing) < count:
            print(f"seeding {count} travellers ...", flush=True)
            password_hash = await hash_password(uuid.uuid4().hex)  # nobody logs in as them
            await connection.execute(
                text(
                    "INSERT INTO users (id, email, name, hashed_password) VALUES (:id, :email, :name, :hash) "
                    "ON CONFLICT DO NOTHING"
                ),
                [
                    {"id": uuid.uuid4(), "email": f"load{n}@load.test", "name": f"Load Traveller {n}", "hash": password_hash}
                    for n in range(count)
                ],
            )
            await connection.execute(
                text(
                    "INSERT INTO user_settings (user_id, time_zone) SELECT id, 'Asia/Karachi' FROM users "
                    "WHERE email LIKE 'load%@load.test' ON CONFLICT DO NOTHING"
                )
            )
            existing = list(
                (await connection.execute(text("SELECT id FROM users WHERE email LIKE 'load%@load.test' ORDER BY email"))).scalars()
            )
        # The editor for --edit-at (the demo seed's; None if it wasn't run).
        editor = await connection.scalar(text("SELECT id FROM users WHERE email = 'editor@roamready.app'"))
    await engine.dispose()
    return [str(user_id) for user_id in existing[:count]], (str(editor) if editor else None)


async def load_catalog(base: str) -> dict:
    """Cities (with their centre) and their place ids, read through the public API once."""
    async with httpx.AsyncClient(base_url=base + "/api/v1", timeout=10) as http:
        cities = (await http.get("/cities")).json()
        catalog = {}
        for city in cities:
            places = (await http.get(f"/cities/{city['id']}/places")).json()
            catalog[city["id"]] = {
                "latitude": city["latitude"],
                "longitude": city["longitude"],
                "places": [place["id"] for place in places],
            }
    return catalog


# ------------------------------------------------------------------ measuring
class Stats:
    def __init__(self):
        self.times = defaultdict(list)
        self.server_errors = defaultdict(int)
        self.limited = defaultdict(int)
        self.network_errors = defaultdict(int)
        self.network_error_kinds = defaultdict(int)
        self.rejected_ops = defaultdict(int)  # reason -> count
        self.timeline = defaultdict(list)  # 5-second bucket -> latencies: WHEN it got slow
        self.started = time.perf_counter()
        self.not_modified = defaultdict(int)
        self.pack_bytes = 0

    def record(self, action: str, response: httpx.Response, started: float) -> None:
        elapsed_ms = (time.perf_counter() - started) * 1000
        self.times[action].append(elapsed_ms)
        self.timeline[int((started - self.started) // 5)].append(elapsed_ms)
        if response.status_code >= 500:
            self.server_errors[action] += 1
        elif response.status_code == 429:
            self.limited[action] += 1
        elif response.status_code == 304:
            self.not_modified[action] += 1

    def report(self, seconds: float) -> None:
        total = sum(len(values) for values in self.times.values())
        print(f"\n{total} HTTP requests in {seconds:.0f} s = {total / seconds:.0f} per second")
        print(f"{'action':<13}{'count':>7}{'p50 ms':>9}{'p95 ms':>9}{'p99 ms':>9}{'304':>6}{'5xx':>6}{'429':>6}{'net':>6}")
        for action in ACTIONS:
            values = sorted(self.times[action])
            if not values:
                continue
            print(
                f"{action:<13}{len(values):>7}{_pct(values, 0.5):>9.1f}{_pct(values, 0.95):>9.1f}{_pct(values, 0.99):>9.1f}"
                f"{self.not_modified[action]:>6}{self.server_errors[action]:>6}{self.limited[action]:>6}{self.network_errors[action]:>6}"
            )
        print(f"\npack files downloaded: {len(self.times['pack_file'])} ({self.pack_bytes / 1024:.0f} KB); rejected push operations: {dict(self.rejected_ops) or 0}")
        if self.network_error_kinds:
            print(f"network errors by kind: {dict(self.network_error_kinds)}")
        print("\ntimeline (all actions):  second   requests   p50 ms   p95 ms")
        for bucket in sorted(self.timeline):
            values = sorted(self.timeline[bucket])
            print(f"{'':>24}{bucket * 5:>4}-{bucket * 5 + 5:<4}{len(values):>8}{_pct(values, 0.5):>9.1f}{_pct(values, 0.95):>9.1f}")


def _pct(values, share):
    return values[min(len(values) - 1, int(len(values) * share))]


# ------------------------------------------------------------------ travellers
async def traveller(base: str, user_id: str, catalog: dict, stats: Stats, stop_at: float) -> None:
    headers = {"Authorization": f"Bearer {create_access_token(uuid.UUID(user_id))}"}
    actions = [name for name, weight in MIX for _ in range(weight)]
    my_cities = random.sample(sorted(catalog), 2)
    state = {
        "cities": my_cities,
        "etags": {},  # URL -> ETag, like OkHttp's / URLSession's cache
        "manifest_etag": None,
        "packs": {},  # city -> sha256 of the pack I hold
        "cursor": None,
        "trip_id": str(uuid.uuid4()),
        "stops": [],  # [(stop id, sort key, visited)], in order
    }
    async with httpx.AsyncClient(base_url=base, headers=headers, timeout=10) as http:
        await asyncio.sleep(random.random() * 2)  # don't all start in the same millisecond
        # A new trip, through the real push (the phone's first action).
        create = {"opId": str(uuid.uuid4()), "type": "CREATE_TRIP", "tripId": state["trip_id"], "cityId": my_cities[0], "title": "Load trip"}
        await http.post("/api/v1/me/sync/push", json={"operations": [create]})
        while time.perf_counter() < stop_at:
            action = random.choice(actions)
            started = time.perf_counter()
            try:
                response = await _do(http, action, catalog, state, stats)
            except httpx.HTTPError as error:
                stats.network_errors[action] += 1
                stats.network_error_kinds[type(error).__name__] += 1
                await asyncio.sleep(1)
                continue
            stats.record(action, response, started)
            await asyncio.sleep(random.uniform(0.5, 1.5))


def near(city: dict, kilometres: float = 3.0) -> dict:
    """A random point within ~3 km of the city's centre (1 degree of latitude ~ 111 km)."""
    spread = kilometres / 111
    return {"lat": round(city["latitude"] + random.uniform(-spread, spread), 5), "lng": round(city["longitude"] + random.uniform(-spread, spread), 5)}


async def get_cached(http: httpx.AsyncClient, url: str, state: dict, **kwargs) -> httpx.Response:
    """A GET with If-None-Match from the last answer, like the apps' HTTP cache."""
    etag = state["etags"].get(url)
    response = await http.get(url, headers={"If-None-Match": etag} if etag else {}, **kwargs)
    if response.status_code == 200 and response.headers.get("ETag"):
        state["etags"][url] = response.headers["ETag"]
    return response


async def _do(http: httpx.AsyncClient, action: str, catalog: dict, state: dict, stats: Stats) -> httpx.Response:
    city_id = random.choice(state["cities"])
    city = catalog[city_id]
    if action == "cities":
        return await get_cached(http, "/api/v1/cities", state)
    if action == "city_places":
        return await get_cached(http, f"/api/v1/cities/{city_id}/places", state)
    if action == "place":
        return await get_cached(http, f"/api/v1/places/{random.choice(city['places'])}", state)
    if action == "nearby":
        return await http.get("/api/v1/places/nearby", params=near(city))
    if action == "locate":
        return await http.get("/api/v1/cities/locate", params=near(city, 20))
    if action == "search":
        return await http.get("/api/v1/search", params={"q": random.choice(WORDS), **near(city)})
    if action == "pull":
        response = await http.get("/api/v1/me/sync/pull", params={"cursor": state["cursor"]} if state["cursor"] else {})
        if response.status_code == 200:
            state["cursor"] = response.json()["cursor"]
        return response
    if action == "push":
        response = await http.post("/api/v1/me/sync/push", json={"operations": [next_operation(catalog, state)]})
        if response.status_code == 200:
            for result in response.json()["results"]:
                if result["status"] != "APPLIED":
                    stats.rejected_ops[result.get("reason")] += 1
        return response
    if action == "sync_all":
        return await sync_all(http, state, stats)
    return await http.get(f"/api/v1/me/trips/{state['trip_id']}/route")


def next_operation(catalog: dict, state: dict) -> dict:
    """
    Add a stop (a place not in the trip yet: the API refuses a place twice,
    DUPLICATE_PLACE), tick one, move one to the front, or remove one.
    `stops` mirrors the server: [stop id, sort key, visited, place id], in order.
    """
    stops = state["stops"]
    op = {"opId": str(uuid.uuid4())}
    choice = random.random()
    in_trip = {stop[3] for stop in stops}
    free = [place for place in catalog[state["cities"][0]]["places"] if place not in in_trip]
    if free and (not stops or (choice < 0.5 and len(stops) < MAX_STOPS)):
        key = key_between(stops[-1][1] if stops else None, None)
        stop = [str(uuid.uuid4()), key, False, random.choice(free)]
        stops.append(stop)
        return {**op, "type": "ADD_STOP", "stopId": stop[0], "tripId": state["trip_id"], "placeId": stop[3], "sortKey": key}
    if not stops:  # nothing to add and nothing to change: rename the trip instead
        return {**op, "type": "RENAME_TRIP", "tripId": state["trip_id"], "title": f"Load trip {random.randint(1, 99)}"}
    index = random.randrange(len(stops))
    stop = stops[index]
    if choice < 0.75:
        stop[2] = not stop[2]
        return {**op, "type": "SET_STOP_VISITED", "stopId": stop[0], "visited": stop[2]}
    if choice < 0.9 and index > 0:
        stop[1] = key_between(None, stops[0][1])
        stops.insert(0, stops.pop(index))
        return {**op, "type": "MOVE_STOP", "stopId": stop[0], "sortKey": stop[1]}
    stops.pop(index)
    return {**op, "type": "REMOVE_STOP", "stopId": stop[0]}


async def sync_all(http: httpx.AsyncClient, state: dict, stats: Stats) -> httpx.Response:
    """The app's "Sync all": the manifest, then only the packs whose sha256 changed."""
    headers = {"If-None-Match": state["manifest_etag"]} if state["manifest_etag"] else {}
    response = await http.get("/api/v1/packs/manifest", headers=headers)
    if response.status_code != 200:
        return response
    state["manifest_etag"] = response.headers.get("ETag")
    for pack in response.json()["packs"]:
        if pack["cityId"] in state["cities"] and state["packs"].get(pack["cityId"]) != pack["sha256"]:
            started = time.perf_counter()
            file = await http.get(pack["url"])  # /static/packs/<city>.<hash>.json.gz, from nginx's disk
            stats.record("pack_file", file, started)
            if file.status_code == 200:
                state["packs"][pack["cityId"]] = pack["sha256"]
                stats.pack_bytes += len(file.content)
    return response


# ------------------------------------------------------------------ events during the run
async def edit_lisbon(base: str, editor_id: str | None, after: float) -> None:
    """An editor changes a Lisbon place: a new city version, a new pack, a new manifest."""
    await asyncio.sleep(after)
    if editor_id is None:
        print("\n[--edit-at skipped: no editor@roamready.app; run the demo seed first]", flush=True)
        return
    headers = {"Authorization": f"Bearer {create_access_token(uuid.UUID(editor_id))}"}
    async with httpx.AsyncClient(base_url=base + "/api/v1", headers=headers, timeout=10) as http:
        current = await http.get("/admin/places/belem-tower")
        rating = round(random.uniform(4.0, 4.9), 1)
        response = await http.patch(
            "/admin/places/belem-tower", json={"rating": rating}, headers={"If-Match": current.headers["ETag"]}
        )
    print(f"\n[{after:.0f} s] an editor set belem-tower's rating to {rating}: HTTP {response.status_code}", flush=True)


def api_containers() -> list[str]:
    return subprocess.run(["docker", "compose", "ps", "-q", "api"], capture_output=True, text=True).stdout.split()


async def wait_healthy(container: str) -> None:
    for _ in range(120):
        status = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Health.Status}}", container], capture_output=True, text=True
        ).stdout.strip()
        if status == "healthy":
            return
        await asyncio.sleep(0.5)


# nginx's fail_timeout (deploy/nginx/nginx.conf) + a margin. "Healthy" to
# Docker isn't "trusted again" by nginx: restarting the next replica before
# nginx uses this one again leaves it with none (the 502 storm we measured).
NGINX_TRUST_SECONDS = 3 + 2


async def rolling_restart(after: float, started_at: float) -> None:
    """
    One replica at a time: stop (graceful), start, wait until Docker says
    healthy AND nginx's fail_timeout has passed; then the next.
    """
    await asyncio.sleep(after)
    for container in api_containers():
        moment = time.perf_counter() - started_at
        print(f"\n[{moment:.0f} s] restarting API replica {container[:12]} ...", flush=True)
        began = time.perf_counter()
        await asyncio.to_thread(subprocess.run, ["docker", "stop", container], capture_output=True)
        stopped = time.perf_counter() - began
        await asyncio.to_thread(subprocess.run, ["docker", "start", container], capture_output=True)
        await wait_healthy(container)
        print(f"[stopped in {stopped:.1f} s, healthy again {time.perf_counter() - began:.1f} s after the stop]", flush=True)
        await asyncio.sleep(NGINX_TRUST_SECONDS)


# ------------------------------------------------------------------ nginx's view
LOG_LINE = re.compile(r'"(?:GET|HEAD|POST|PATCH|PUT|DELETE) (?P<path>\S+) [^"]*" (?P<status>\d{3}) (?P<bytes>\d+) cache=(?P<cache>\S+) upstream=(?P<upstream>\S+)')


def group_of(path: str) -> str | None:
    path = path.split("?")[0]
    if path.startswith("/static/packs/"):
        return "pack files"
    if path.startswith("/api/v1/packs/"):
        return "manifest"
    if path in ("/api/v1/places/nearby", "/api/v1/cities/locate"):
        return None  # never cached, on purpose
    if path.startswith(("/api/v1/cities", "/api/v1/places/")):
        return "catalog"
    return None


def nginx_hit_rate(since: str) -> None:
    """THE PACK HIT RATE, from nginx's log: requests answered without reaching the API."""
    logs = subprocess.run(
        ["docker", "compose", "logs", "--no-log-prefix", "--since", since, "proxy"], capture_output=True, text=True
    ).stdout
    counts = defaultdict(lambda: defaultdict(int))
    sent = defaultdict(int)
    for line in logs.splitlines():
        match = LOG_LINE.search(line)
        if match is None:
            continue
        group = group_of(match["path"])
        if group is None:
            continue
        counts[group]["total"] += 1
        counts[group][f"cache={match['cache']}"] += 1
        if match["upstream"] == "-":
            counts[group]["nginx alone"] += 1
        sent[group] += int(match["bytes"])
    print("\nnginx (its own log): requests answered WITHOUT the API")
    for group in ("pack files", "manifest", "catalog"):
        values = counts[group]
        if not values["total"]:
            continue
        share = 100 * values["nginx alone"] / values["total"]
        detail = {key: value for key, value in sorted(values.items()) if key.startswith("cache=")}
        print(f"  {group:<11} {values['nginx alone']:>6} of {values['total']:<6} = {share:5.1f} %   {sent[group] / 1024:8.0f} KB sent   {detail}")


async def main(arguments) -> None:
    users, editor = await seed(arguments.db_url, arguments.users)
    catalog = await load_catalog(arguments.base)
    since = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    stats = Stats()
    started = time.perf_counter()
    stop_at = started + arguments.duration
    tasks = [traveller(arguments.base, user, catalog, stats, stop_at) for user in users]
    if arguments.edit_at:
        tasks.append(edit_lisbon(arguments.base, editor, arguments.edit_at))
    if arguments.restart_at:
        tasks.append(rolling_restart(arguments.restart_at, started))
    results = await asyncio.gather(*tasks, return_exceptions=True)
    failures = [result for result in results if isinstance(result, Exception)]
    stats.report(time.perf_counter() - started)
    nginx_hit_rate(since)
    if failures:
        print(f"\n{len(failures)} simulated travellers stopped with an error, e.g. {failures[0]!r}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="http://localhost:8090")
    parser.add_argument("--db-url", required=True)
    parser.add_argument("--users", type=int, default=300)
    parser.add_argument("--duration", type=int, default=60)
    parser.add_argument("--edit-at", type=float, default=0)
    parser.add_argument("--restart-at", type=float, default=0)
    asyncio.run(main(parser.parse_args()))
