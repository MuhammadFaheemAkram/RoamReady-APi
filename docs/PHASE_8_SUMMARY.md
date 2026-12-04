# Phase 8 Summary: Production

## 🎯 Phase Goal

Seven phases built the features. This phase checks that they **survive real conditions**:
- they run in containers;
- two API replicas sit behind a proxy;
- the proxy plays the CDN for the city packs;
- traces cross the worker;
- a fuzzer sends requests nobody thought of;
- 300 travellers use the app at once;
- an API replica is restarted in the middle of it.

- **Docker Compose:**
  - PostgreSQL + PostGIS;
  - Redis;
  - two API replicas and the worker;
  - Jaeger;
  - nginx, acting as the **pack CDN** (pack files from disk, the manifest and the catalog cached briefly) and as the load balancer.
- **OpenTelemetry:** one trace per request: its SQL, its Redis calls, the job it queued, and that job's calls to OpenStreetMap. Off by default; on in Compose.
- **Schemathesis** over every operation in the OpenAPI schema.
- **A mixed load test** (`scripts/load_mixed.py`): catalog, nearby, search, sync push/pull, "Sync all" with pack downloads, routes. Optionally an editor's change and a rolling restart during the run.
- **Measurements:**
  - nearby at 1M places in the Docker PostGIS;
  - the pack hit rate in nginx;
  - a rolling restart with no dropped requests.

Three questions make this phase interesting:
- **Is it really the same app in production?** Different processes, ports and network, and a proxy in front. Things that were true on `localhost` (the client's IP, a single process, one connection pool) stop being true.
- **What does "no dropped requests" take?** It took more than a graceful shutdown: the proxy also had to agree that the restarted replica was alive again.
- **What finds the bugs tests don't?** A fuzzer finds inputs nobody imagined. Load finds timing. Traces find where the time goes. All three found real bugs here.

## 🧱 What Was Implemented

**Containers** (`Dockerfile`, `docker-compose.yml`, `deploy/nginx/nginx.conf`):

| Service | What | Notes |
| --- | --- | --- |
| `db` | PostgreSQL 18 + PostGIS 3.6, `pg_stat_statements` | `imresamu/postgis:18-3.6-bookworm` (the official `postgis/postgis` is amd64-only), `127.0.0.1:5450` |
| `redis` | Redis 8, append-only file | the job queue |
| `jaeger` | Jaeger 2 all-in-one | UI on `127.0.0.1:16690`; OTLP only inside the network |
| `migrate` | `alembic upgrade head`, then exits | builds the image (only once, not per service) |
| `catalog` | `scripts.import_content` + the packs into the `packs` volume | safe on every start (unchanged = no-op) |
| `seed` | the demo accounts (profile `demo`, by hand) | |
| `api` ×2 | Uvicorn, one process each, **pool 20, overflow 0** | the `packs` volume read-only; healthcheck on `/ready`; no published port |
| `worker` | arq, pool 10 / 0 | writes the packs; `./secrets` read-only (FCM) |
| `proxy` | nginx 1.28 on `:8090` | the pack CDN + the cache + the load balancer |

The image:
- `python:3.15-slim`;
- runs as a non-root user (uid 1000);
- has no `.env`, tests or docs (`.dockerignore`).

Uvicorn runs with:
- `--proxy-headers --forwarded-allow-ips '*'`;
- `--timeout-graceful-shutdown 10`;
- `--timeout-keep-alive 75` (longer than nginx's 60 s, so nginx always closes an idle connection first).

**nginx as the pack CDN:**

| Path | Who answers | Cache |
| --- | --- | --- |
| `/static/packs/<city>.<hash>.json.gz` | nginx, from the `packs` volume (`sendfile`, `open_file_cache`) | `immutable`, a year; a missing file falls back to the API (`try_files $uri @api`) |
| `/api/v1/packs/...` (manifest, 302s) | nginx's cache, filled from the API | the API's `max-age=60`; stampede lock; stale-while-revalidate; revalidated with the ETag |
| `/api/v1/cities...`, `/api/v1/places/{id}` | nginx's cache | the API's `max-age=300` |
| `/api/v1/places/nearby`, `/api/v1/cities/locate` | the API, **never cached** | they depend on where you are |
| everything else | the API | the API's own `private` headers |

**Tracing** (`app/core/tracing.py`, adapted from DevJourney's):
- Instrumented: FastAPI, SQLAlchemy, Redis and **httpx** (new: the Overpass calls).
- The trace context travels in the arq job's kwargs, so a job's spans continue the request that queued it. `traced_job` wraps every job and cron.
- Every response carries `X-Trace-Id`; every JSON log line carries `trace_id`.
- Off by default (`OTEL_ENABLED=false`); in Compose every replica and the worker send to Jaeger.
- Health checks aren't traced. A lonely database call (no request or job around it) isn't traced either.
- **The query string is dropped** from the span's URL (`drop_query_string`): nearby's `?lat=&lng=` is the traveller's location.

**Fuzzing** (`scripts/fuzz_api.py`, `scripts/fuzz_baseline.json`):
- Runs on the TEST database: fresh tables, the catalog, its packs and an admin account.
- Uses port 8019, Redis db 12 and `OSM_PROVIDER=fake`, with rate limits off.
- The baseline is 13 accepted findings, all business rules a schema can't express:
  - a 412 / 428 without the right `If-Match`;
  - a merge into a place in another city;
  - a push to a trip that doesn't exist.

**What the fuzzer found, and the fixes** (all in `tests/test_fuzz_findings.py`, 17 tests):

| Finding | Before | Fix |
| --- | --- | --- |
| A path id or `?before=` bigger than BIGINT (7 routes added after Phase 1) | **500**: asyncpg refused to send it | `RowId` and `PageBefore` types in `app/api/params.py`, with `le=BIGINT_MAX` |
| `tripReminders: 0` | read as `false` | `ClientBool` = `StrictBool` |
| `visited: 1`, `visitedAt: 0`, `visitedAt: "1764766800"` | read as `true` / 1970 / a date | `ClientBool`; `ClientDateTime` refuses numbers |
| `startDate: 0` | read as 1970-01-01 | `NotANumberDate` |
| `longitude: false` | read as 0.0 (the Gulf of Guinea) | `NotABoolean` on coordinates and ratings |
| `imageUrl: "https://x\u0085y"` | the schema's regex refused it, Python's accepted it | `HTTPS_URL_PATTERN` = printable ASCII, the same for both |
| `sortKey: "V-"` | the schema had **no pattern** | the Field first, the validator last (see below) |
| raw `"ge"` / `"le"` keys in the schema | unreadable to client generators | the same ordering fix |
| `/packs/{cityId}`, `/static/packs/{file}` | documented as 200 JSON | a 302 with `Location`, and a 200 `application/gzip` |
| `/search?q=` of 1,000 characters | refused at 100, undocumented | `max_length=100` in the schema |

Results:
- the first run: 4,007 cases, **32 failures**;
- after the fixes: seed 99, 60 examples per operation, **5,469 cases, 0 failures**.

**The load test** (`scripts/load_mixed.py`):
- 300 travellers, ~1 s of "reading time" between actions.
- The seeding writes straight to the database, and the tokens are signed with `JWT_SECRET_KEY` (300 logins would measure Argon2, not the app).
- Every traveller creates a trip through the real sync push.
- `--edit-at`: an editor PATCHes a Lisbon place with `If-Match`, the worker rebuilds the pack, and the phones download it.
- `--restart-at`: a rolling restart that waits until each replica is healthy **and** nginx trusts it again.
- nginx's own log gives the hit rate.

**Settings:**
- `app_version` is now 0.8.0, with a new User-Agent.
- `OTEL_ENABLED`, `OTEL_EXPORTER_ENDPOINT` and `OTEL_SAMPLE_RATIO` are new.
- `POSTGRES_PASSWORD`: only Compose reads it, but `.env` must pass Settings' "no extra variables" rule.

### Measurements (Colima, 4 CPUs, 6 GB, Apple Silicon)

**Load, 300 travellers, 60 s, with an editor's change at 20 s and a rolling restart at 30 s:**
- 17,552 requests, **286 a second**;
- **0 server errors, 0 network errors, 0 rejected pushes**.

| Action | Count | p50 ms | p95 ms | p99 ms |
| --- | --- | --- | --- | --- |
| cities (mostly 304) | 2,392 | 2.2 | 7.4 | 33.8 |
| nearby | 3,466 | 6.5 | 132.5 | 659.3 |
| search | 1,296 | 9.1 | 142.7 | 659.5 |
| pull | 2,354 | 12.0 | 210.4 | 748.7 |
| push | 2,035 | 16.2 | 214.6 | 703.2 |
| sync all (manifest, mostly 304) | 1,483 | 2.5 | 12.3 | 28.5 |
| pack file | 598 | 2.1 | 6.7 | 14.0 |

The p95 and p99 above include three bad moments:
- **0–5 s:** the warm-up, with 300 travellers starting at once (p95 1.1 s);
- **30–35 s:** the first replica restarting (p95 249 ms);
- **40–45 s:** the second replica restarting (p95 171 ms).

The steady 5-second windows have **p95 of 16–39 ms**.

**The pack hit rate (nginx's own log): requests nginx answered without the API.**

| Group | Answered by nginx alone | How |
| --- | --- | --- |
| pack files | **598 of 598 = 100 %** | from disk (`cache=-`: not a cache, a file) |
| manifest | **1,483 of 1,483 = 100 %** | 1,449 HIT, 33 UPDATING, 1 STALE |
| catalog | **4,942 of 4,942 = 100 %** | 4,927 HIT, 12 STALE, 3 UPDATING |

UPDATING and STALE mean stale-while-revalidate at work: the expired copy is served while ONE request refreshes it. Not one traveller waited for a refresh.

**The rolling restart:**
- Each replica stopped in 0.8 s and was healthy 6.2 s later.
- **0 dropped requests.**
- nginx logged 2 upstream errors: a connection reset by the stopping replica, and a refused connect. Both requests were retried on the other replica (`proxy_next_upstream`); the travellers saw two slow answers, not errors.

**Nearby at 1M places, in the Docker PostGIS** (`scripts/measure_geo.py`, in a separate `roamready_measure` database, median of 5):

| Query | Docker (Colima) | Phase 2 (Postgres.app) |
| --- | --- | --- |
| nearby 2 km, GiST index | **2.11 ms** | 1.08 ms |
| the same, indexes off | 452 ms | 251 ms |
| nearest 20, KNN `<->` | 2.70 ms | 2.09 ms |
| search "eifel" (rare), GIN trigram | 0.05 ms | 0.02 ms |
| search "musem" (common), GIN trigram | 144 ms | 150 ms |
| locate, 8 boxes | 0.02 ms | 0.01 ms |

- The same plans; the index still wins ~215×.
- The VM costs about 2× on a full scan (4 virtual CPUs, a virtualized disk), and ~1 ms on the indexed query.
- The inserts took 25.7 s (Phase 2: 32 s).
- The table is 223 MB, with a 70 MB GiST index and a 55 MB GIN index.

**A real OpenStreetMap import through the stack (Rome):**
- SUCCEEDED: 593 fetched, 150 staged, 3 duplicates.
- 2 requests: Overpass answered 502 once, and the client retried it.
- In Jaeger it's **one trace of 36 spans across both services**:
  - `POST /admin/imports` (49 ms);
  - the job (42.7 s);
  - Overpass 502 (1.2 s), then 200 (39.7 s);
  - the staging SQL.

## 🧠 Backend Concepts Demonstrated

- **A container is not a dev machine:** no `.env` in the image, a non-root user, one process per container, health vs readiness, `stop_grace_period` longer than the app's own graceful timeout.
- **A CDN in front of content-addressed files:** names that never change their bytes make `immutable` safe. The origin serves the manifest; the edge serves the bytes.
- **Shared caches honour the origin's headers:** nginx stores only what the API marks `public`, for as long as it says. One rule, in one place.
- **Stampede protection:** `proxy_cache_lock` sends ONE request to the origin for a key; `proxy_cache_background_update` + `use_stale updating` keep serving the old copy meanwhile.
- **Trusting proxy headers is a security decision:** `X-Forwarded-For` must be OVERWRITTEN at the edge, or anyone can choose their own IP address (and rate limit).
- **Distributed tracing:** context propagation across a queue; sampling; what NOT to record (locations in URLs).
- **Property-based API testing from the schema:** the schema is the contract, so a wrong schema is a bug too.
- **Strict vs lax parsing:** a mobile client never means `0` when it says "false". Accepting it hides client bugs.
- **Connection pools under load:** overflow connections are closed when they come back, and opening a PostgreSQL connection is expensive (a fork + SCRAM).
- **Rolling restarts:** graceful shutdown on the app side, retries and failure detection on the proxy side, and a deploy that waits for both.
- **Measuring honestly:** the same script in a new environment; warm-up and restart windows reported, not hidden.

## 🔄 Data Flow

**A traveller's "Sync all" in production:**

```text
phone ── GET /api/v1/packs/manifest (If-None-Match: "m-3f2a…") ──► nginx :8090
         nginx cache HIT (max-age=60, from the API's headers)
         ETag matches ──► 304, no body; the API never saw it
phone ── (one of my cities changed) GET /static/packs/lisbon.9c1e….json.gz ──► nginx
         file on the `packs` volume ──► 200, sendfile, immutable
         phone gunzips, checks the SHA-256 from the manifest, saves it
```

**An editor's change, end to end:**

```text
editor ── PATCH /admin/places/belem-tower (If-Match) ──► nginx ──► api #1
          commit: new rating, city version +1, audit row
          enqueue build_pack(lisbon) ── Redis ──► worker (same trace id)
          worker writes lisbon.<new hash>.json.gz to the `packs` volume
≤ 60 s:   nginx's manifest copy expires; ONE background request refreshes it
          (the others get the old copy: UPDATING)
phones:   new manifest ETag ──► a 200 with the new sha256 ──► download from nginx's disk
```

**A rolling restart:**

```text
docker stop api-1         SIGTERM: Uvicorn stops accepting, finishes in-flight (≤ 10 s)
nginx                     a connect to api-1 fails ──► marked down for 3 s,
                          the request is retried on api-2 (proxy_next_upstream)
docker start api-1        new container (maybe a new IP; nginx re-resolves every 5 s)
healthcheck /ready ok     Docker: healthy (~6 s)
wait 3 + 2 s              nginx: fail_timeout over, api-1 trusted again
docker stop api-2         ... the same
```

## 📁 Important Files

| File | Purpose |
| --- | --- |
| `Dockerfile` | the API/worker image: slim, non-root, no secrets |
| `.dockerignore` | keeps `.env`, `secrets/`, `.venv/`, tests and docs out of the image |
| `docker-compose.yml` | the whole stack, with the connection budget and the reasons in comments |
| `deploy/nginx/nginx.conf` | the pack CDN, the cache rules, the load balancer, the XFF overwrite |
| `app/core/tracing.py` | OpenTelemetry setup, `traced_job`, `drop_query_string` |
| `app/api/params.py` | `BIGINT_MAX`, `RowId`, `PageBefore` |
| `app/schemas/common.py` | `ClientBool`, `ClientDateTime`, `NotANumberDate`, `NotABoolean`, `ClientFloat` |
| `scripts/fuzz_api.py` | Schemathesis over every operation, on the test database |
| `scripts/fuzz_baseline.json` | the 13 findings we read and accepted |
| `scripts/load_mixed.py` | the mixed load test, the editor's change, the rolling restart, the hit rate |
| `tests/test_tracing.py` | 8 tests: one trace per request, the job continues it, Overpass spans, no query string |
| `tests/test_fuzz_findings.py` | 17 tests: every fuzz finding, so it can't come back |

## 🧩 Important Classes

| Name | Where | What |
| --- | --- | --- |
| `SkipOrphanClientSpans` | `core/tracing.py` | a sampler: a DB or Redis call with no request or job around it isn't traced |
| `traced_job` | `core/tracing.py` | wraps an arq job: continues the trace from `trace_context`, marks failures as error spans |
| `drop_query_string` | `core/tracing.py` | the server span's URL without `?lat=&lng=` |
| `RowId`, `PageBefore` | `api/params.py` | integer parameters that fit PostgreSQL's BIGINT |
| `ClientBool`, `ClientFloat`, `NotANumberDate` | `schemas/common.py` | refuse the lax coercions (0 → false, false → 0.0, 0 → 1970) |
| `TripDate`, `SortKey` | `schemas/sync.py` | the Field first, the validator last: the schema keeps its bounds and pattern |

## 🎤 Interview Notes

- **"Your API is behind a load balancer. How do you get the client's IP?"**
  - From `X-Forwarded-For`, but only as written by a proxy you trust, and the edge must overwrite it.
  - Found here: nginx appended (`$proxy_add_x_forwarded_for`) and Uvicorn trusted all and took the first entry. Anyone could send `X-Forwarded-For: 1.2.3.4` and get a fresh rate limit on every request.
  - Fixed with `proxy_set_header X-Forwarded-For $remote_addr`, and tested: 429 after 20 logins even with a changing header.
- **"How do you deploy with zero downtime?"**
  - Graceful shutdown in the app, readiness checks, and a proxy that retries a failed connect on another replica.
  - Restart one replica at a time, and wait until the proxy trusts the restarted one again.
  - The first run here dropped 753 requests: nginx still had replica 1 marked down (`fail_timeout` 10 s) when replica 2 went down, so it had no live upstream. The fix was `fail_timeout=3s`, plus a deploy that waits for it. The rerun dropped 0.
- **"p95 jumped every minute. How did you find it?"**
  - The traces: the slow span was `connect`, not a query.
  - The pool had 10 kept + 10 overflow. Overflow connections are closed when returned, so each burst opened new PostgreSQL sessions: 83 in 30 s, each a fork + SCRAM, ~1 s apiece when they piled up.
  - Fix: pool 20, overflow 0. 0 new connections in a 20-s run; p95 from 1.2 s to ~20 ms.
- **"What does Schemathesis find that your tests don't?"**
  - Inputs nobody imagines: 2^63 in a path, `0` for a boolean, U+0085 in a URL.
  - Also mismatches between the schema and the code (a redirect documented as JSON, a pattern missing from the schema).
  - Here: 32 failures, 7 of them 500s, in an API with 474 passing tests.
- **"What do you cache at the CDN?"**
  - Content-addressed files: forever.
  - The manifest: briefly, with revalidation.
  - Anything that depends on the user or their location: never. Both nginx's rules and the API's headers say so, and the location rules are written BEFORE the catalog rule (regex locations match in order).
- **"Why not trace query strings?"**
  - They hold user data: here, the traveller's exact location.
  - Traces go to another system, with other retention and other readers.

## ✅ Learning Checklist

- [ ] I can start the stack, read `docker compose ps`, and explain why `migrate` and `catalog` must finish before `api` starts.
- [ ] I can explain why the pack files never reach the API, and prove it from nginx's log (`cache=- upstream=-`).
- [ ] I can explain HIT / MISS / UPDATING / STALE / REVALIDATED, and what `proxy_cache_lock` prevents.
- [ ] I can show why appending to `X-Forwarded-For` defeats a per-IP rate limit.
- [ ] I can find a request's trace in Jaeger from its `X-Trace-Id`, and follow it into the worker.
- [ ] I can explain why `Annotated[float, BeforeValidator(...), Field(ge=-90)]` writes a broken schema.
- [ ] I can run the fuzzer, read a failure, and decide: a bug, or the baseline.
- [ ] I can explain pool size vs overflow, and why overflow connections churn.
- [ ] I can explain each step of a rolling restart and what `fail_timeout` has to do with it.

## 🔮 Future Improvements

- **Real object storage + CDN** (S3 + CloudFront, or R2 + Cloudflare) for the packs. The worker uploads; nginx's location becomes the CDN's origin rule.
- **PgBouncer** in transaction mode, once there are more replicas than PostgreSQL connections can cover.
- **Tail-based sampling** in an OpenTelemetry Collector: keep every slow or failed trace, 5 % of the rest.
- **A real health gate for deploys:** an orchestrator (Kubernetes readiness + `maxUnavailable: 0`, or ECS) instead of a script that waits.
- **nginx Plus / a cloud LB with active health checks**, so no request has to fail to discover a dead replica.
- **Fuzz in CI**, with the baseline as a reviewed file.
- **The other backends:** DevJourney's and ConnectHub's nginx configs append to `X-Forwarded-For` (`$proxy_add_x_forwarded_for`) behind Uvicorn's `--forwarded-allow-ips '*'`, and keep the default `fail_timeout`: the same two findings apply there.

## ▶️ How to Run

```bash
colima start --cpu 4 --memory 6
```

```bash
docker compose up --build -d
```

```bash
docker compose ps
```

Open http://localhost:8090/docs (the API through nginx) and http://localhost:16690 (Jaeger).

The load test (rate limits off; the DB URL uses `POSTGRES_PASSWORD` from `.env`):

```bash
COMPOSE_RATE_LIMIT_ENABLED=false docker compose up -d
```

```bash
DB="postgresql+asyncpg://roamready_api_user:$(grep '^POSTGRES_PASSWORD=' .env | cut -d= -f2-)@127.0.0.1:5450/roamready_db" && PYTHONPATH=. .venv/bin/python -m scripts.load_mixed --db-url "$DB" --users 300 --duration 60 --edit-at 20 --restart-at 30
```

The fuzzer (the TEST database; no stack needed):

```bash
PYTHONPATH=. .venv/bin/python -m scripts.fuzz_api --examples 60 --seed 99
```

Stop everything (the data and packs stay in the volumes):

```bash
docker compose down
```
