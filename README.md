# RoamReady API

The backend for the **RoamReady** travel-guide apps (Android: `~/AndroidStudioProjects/RoamReady`, iOS: `~/BitFuse/iOS/RoamReady`). It is the 7th backend in this learning series, and the first with **maps**: every city and place has real coordinates, stored with **PostGIS**.

- **Stack:** async FastAPI, SQLAlchemy 2 (`AsyncSession`, asyncpg), Alembic, PostgreSQL 18 + PostGIS 3.6, Redis + arq (from Phase 4), pytest. It is the same stack as Evently, Momentum, ConnectHub and DevJourney.
- **Port:** 8010.
- **Plan:** [docs/ROADMAP.md](docs/ROADMAP.md) has 8 backend phases, then the Android and iOS integrations (7A/7B).

**Phase 1:**
- accounts, login and settings;
- the merged catalog (8 cities, 29 places) with coordinates;
- public catalog reads with HTTP caching.

**Phase 2:**
- places near a point, nearest first, with distances in metres;
- "which city am I in?" (city boxes, then the nearest city within 50 km);
- one search box for cities and places that forgives typos and accents and prefers what's near you;
- measured on 1M generated places, and checked with Hypothesis property tests.

**Phase 3:**
- your own saved places and trips (stops in order, ticked as visited), following you to any phone;
- offline sync: the app pushes what it did (operations, safe to retry) and pulls what changed (a cursor that never skips a change);
- stop order with sort keys, so two people moving stops offline never collide;
- the demo traveller has a Lisbon trip.

**Phase 4:**
- shared trips: invite people with a link, as editors or viewers; change roles, hand a trip over, remove people, leave;
- one permission check for every route and every sync operation;
- the pull brings other people's edits, a whole trip when you join, and its removal when you leave;
- a trip's activity ("Ali added Belém Tower") and a push to the others, at most one per trip every 5 minutes (the first worker: Redis + arq, FCM behind `PUSH_PROVIDER`);
- account deletion that hands shared trips to an editor;
- a second demo traveller shares the Lisbon trip.

**Phase 5:**
- trip dates (calendar days in the CITY's time zone) and a day for each stop, plus notes and "visited at";
- the route: each leg's distance and an estimated walk;
- "optimize": a shorter order (nearest neighbour + 2-opt; from Phase 7: exact up to 8 stops, Or-opt above), proposed as ready-to-push moves;
- "split into days": nearby stops on the same day, the same number each day;
- "your trip starts tomorrow" at 18:00 in the trip's city (a cron job in the worker);
- the demo trip is on 12–13 May 2027, planned over two days.

**Phase 6:**
- offline city packs: one gzipped file per city (its details and every place, exactly as the API returns them), named by the SHA-256 of its content and cached for a year;
- a manifest (`/packs/manifest`) that tells a phone which packs changed, with an ETag (a repeat "Sync all" is one 304);
- packs are rebuilt only when a city's content really changed, by the worker, the import and an hourly cron, and old files are cleaned up after 7 days;
- an admin API for editors: change cities and places with `If-Match` (no lost updates), the content files' rules, and an audit log; every change rebuilds that city's pack;
- the import no longer overwrites a city an editor changed (`--force` does), and hands it back to the files once they match;
- measured: packs are 43 % of the JSON's size; a repeat "Sync all" goes from 9 requests to 1.

**Phase 7:**
- importing places from OpenStreetMap (the Overpass API): an admin asks for "Lisbon", the worker fetches, parses and stages up to 150 candidates (and a weekly cron refreshes every city);
- a resilient HTTP client: timeouts, retries with exponential backoff and full jitter, `Retry-After`, a circuit breaker, one request at a time per worker;
- duplicates of catalog places found in one SQL query (the same OSM element, or a similar name within 150 m);
- a moderation queue for editors: approve (a new place, with "© OpenStreetMap contributors" on it), reject, or merge into an existing place; every approval rebuilds the city's pack;
- crash-safe runs: a lease with a heartbeat, a fencing token, batches that commit on their own, and an upsert, so a run killed half-way resumes without duplicates;
- sabotage tests (a 429 storm, timeouts, nonsense answers, a crash mid-run) on a REAL recorded Overpass answer; no test touches the network;
- the trip optimizer is now exact for a normal day (up to 8 stops), and adds Or-opt moves above that.

**Phase 8 (this version):**
- Docker Compose: PostgreSQL + PostGIS, Redis, two API replicas, the worker, Jaeger, and nginx as the **pack CDN** (pack files from disk, the manifest and the catalog cached briefly) and the load balancer;
- OpenTelemetry: one trace per request, continued by the job it queued and its calls to OpenStreetMap (off by default, on in Compose; locations never recorded);
- Schemathesis over every operation: 32 failures found (7 of them 500s) and fixed, then 5,469 cases with none;
- a mixed load test: 300 travellers, 286 requests a second, 0 errors, nginx answering 100 % of pack, manifest and catalog requests alone;
- a rolling restart with 0 dropped requests (after fixing a 753-request outage the first run found);
- found under load: an `X-Forwarded-For` spoof that bypassed the rate limits, and connection-pool churn (p95 from 1.2 s to ~20 ms).

---

## The catalog: what it is, and why both apps share one

### 1. Two kinds of data in a travel app

| | The catalog | Your data (Phase 3) |
| --- | --- | --- |
| What | cities, places, travel tips | saved places, trips, visited ticks |
| Written by | the RoamReady team (files in `content/`) | you, in the app |
| Read by | everyone, without logging in | only you, and from Phase 4 the people you share a trip with |
| Changes | rarely | all the time, often offline |
| Cache | public: a CDN may keep it | private: never cached by anyone else |

Phase 1 builds the left column. Your data points AT catalog ids (`belem-tower`), so it is built on top in Phase 3.

### 2. What the two apps had before

Both apps are offline-first: the screens read only the local database, and a fake service fills it. But the two fakes have **different catalogs**:

- **Android:** Lisbon, Kyoto and Cape Town, with 9 places (`belem-tower`, `fushimi-inari`, ...).
- **iOS:** Paris, Tokyo, New York, Rome and Barcelona, with 20 places (`paris-eiffel`, `tokyo-sensoji`, ...).
- **Neither has coordinates**, so neither can show distances, "near me" or a map pin.

### 3. What we built: one catalog, eight cities, for both apps

All 8 cities and all 29 places, with the **apps' own ids, texts and images kept**. Each city is one YAML file in `content/cities/`. For each one I added:
- **coordinates** (latitude, longitude) for every city centre and every place;
- the city's **time zone** (`Europe/Lisbon`). From Phase 5, "Day 1 in Tokyo" means a day in Tokyo.

### 4. Why merge, instead of one catalog per app?

- **One content set to maintain.** A typo is fixed once, for both platforms.
- **A trip shared from an iPhone to an Android phone (Phase 4) must point at places BOTH apps know.** With two catalogs, an Android user would open a shared Paris trip and see unknown ids.
- **Keeping the existing ids** means the saved places and trips already on a phone still match after the apps switch to the server (their 7A phase).

### 5. How the catalog gets into the database: content as code

```text
content/cities/lisbon.yaml ──load_content()──> checked Python objects ──import_content()──> cities + places
    (reviewed in git)          (app/domain/content.py)                  (app/services/catalog_import.py)
```

**The content check** refuses bad files, and lists every problem at once:
- typos in keys;
- bad ids, and duplicate place ids across files;
- `http://` links;
- unknown time zones;
- places more than **50 km** from their city's centre. This one check catches swapped latitude/longitude and lost minus signs (Cape Town is at -33.9; +33.9 is in Lebanon).

**The import** works per city:
- It compares a **hash of each city's content**. Unchanged cities aren't touched.
- A changed city gets **version + 1**.
- A city or place removed from the files is **RETIRED**, never deleted: trips may still point at it.
- Running it twice changes nothing, so it is safe after every deploy.

### 6. How the apps download it: HTTP caching

| Request | Answer | Size (measured) |
| --- | --- | --- |
| `GET /cities` | 8 city cards, `ETag: "cities-v1-f1"` | 4,196 bytes |
| `GET /cities/lisbon/places` | 3 places, `ETag: "places-lisbon-all-v1-f1"` | 960 bytes |
| the same, with `If-None-Match: <that ETag>` | **304, no body** | 0 bytes |

Each city has its **own version**, so an edit in Rome doesn't make phones re-download Lisbon. Phase 6 turns these per-city versions into downloadable **offline city packs**.

---

## Quick Start

### Setup (once)

```bash
cd ~/BitFuse/Python/roamready-api
python3.15 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
```

**Databases.** PostGIS must be installed in both databases. `CREATE EXTENSION` needs superuser rights, so run these as your own Postgres.app user (not `roamready_api_user`):

```bash
psql -h localhost -d postgres -c "CREATE ROLE roamready_api_user LOGIN PASSWORD '<a password>'"
```

```bash
psql -h localhost -d postgres -c "CREATE DATABASE roamready_db OWNER roamready_api_user" -c "CREATE DATABASE roamready_test_db OWNER roamready_api_user"
```

```bash
psql -h localhost -d roamready_db -c "CREATE EXTENSION postgis; CREATE EXTENSION pg_trgm; CREATE EXTENSION unaccent"
```

```bash
psql -h localhost -d roamready_test_db -c "CREATE EXTENSION postgis; CREATE EXTENSION pg_trgm; CREATE EXTENSION unaccent"
```

**`.env`** (git-ignored) holds `DATABASE_URL`, `TEST_DATABASE_URL`, `JWT_SECRET_KEY` (32+ characters) and `DEMO_USER_PASSWORD`.

**Redis** (Phase 4) must be running on `localhost:6379` (`brew services start redis`). RoamReady uses database 6 (`REDIS_URL`); the tests never touch Redis.

**Push** (Phase 4). The default `PUSH_PROVIDER=log` writes every push to the worker's log. For real Android pushes, put the RoamReady Firebase project's service-account key in `secrets/` (git-ignored) and set, in `.env`:

```text
PUSH_PROVIDER=fcm
FIREBASE_CREDENTIALS_FILE=secrets/firebase-service-account.json
```

### Run

```bash
.venv/bin/alembic upgrade head
```

```bash
.venv/bin/python -m scripts.seed_demo_data
```

```bash
.venv/bin/uvicorn app.main:app --port 8010
```

The worker (Phase 4: trip pushes; Phase 5: trip reminders every 15 minutes; Phase 6: pack builds and an hourly pack refresh; Phase 7: OpenStreetMap imports, a weekly import of every city on Monday at 03:00, and a resume of stuck runs every 10 minutes), in a second terminal:

```bash
.venv/bin/arq app.jobs.worker.WorkerSettings
```

Open http://127.0.0.1:8010/docs. The demo travellers are `demo@roamready.app` (owns "Lisbon weekend") and `friend@roamready.app` (an editor of it), `editor@roamready.app` is a catalog editor (Phase 6, the admin API) and `admin@roamready.app` an admin (Phase 7: only admins start imports), all with the password `DEMO_USER_PASSWORD` from `.env`. The seed also builds the city packs into `var/packs/` (gitignored).

OpenStreetMap imports (Phase 7) call the public Overpass API (`OVERPASS_URL`) from your machine, one request per city, with a generic User-Agent. To work offline, set `OSM_PROVIDER=fake` in `.env`: the worker then finds no new places. The tests never call the network either way (respx and a recorded answer).

Check the Firebase key (a dry run that sends nothing), or send one real push to a phone:

```bash
.venv/bin/python -m scripts.check_fcm
```

```bash
.venv/bin/python -m scripts.check_fcm --token <the FCM token from the app's log>
```

### Content and tests

```bash
.venv/bin/python -m scripts.import_content --check
```

```bash
.venv/bin/python -m scripts.import_content
```

```bash
.venv/bin/python -m pytest -q
```

```bash
.venv/bin/python -m pyflakes app tests scripts alembic
```

Measure the spatial and trigram indexes on 1M generated places (uses the TEST database, about a minute; don't run the tests at the same time):

```bash
.venv/bin/python -m scripts.measure_geo
```

Measure the packs and "Sync all" before vs after (Phase 6; reads the running API on 8010, writes nothing):

```bash
.venv/bin/python -m scripts.measure_packs
```

Import the files over cities an editor changed (Phase 6; without it, those cities are skipped):

```bash
.venv/bin/python -m scripts.import_content --force
```

Fuzz every endpoint from the OpenAPI schema (Phase 8; uses the TEST database, a few minutes):

```bash
PYTHONPATH=. .venv/bin/python -m scripts.fuzz_api --examples 60 --seed 99
```

### Run it all in Docker (Phase 8)

Everything in containers, as in production: two API replicas behind nginx (the pack CDN), the worker, PostgreSQL + PostGIS, Redis and Jaeger. The ports differ from the development setup, so both can run at once: nginx on **8090**, PostgreSQL on **5450**, Jaeger on **16690**. On a Mac, Docker runs in Colima:

```bash
colima start --cpu 4 --memory 6
```

```bash
docker compose up --build -d
```

```bash
docker compose ps
```

Open http://localhost:8090/docs (through nginx) and http://localhost:16690 (Jaeger: pick `roamready-api`). Every response has an `X-Trace-Id` to search for. The demo accounts:

```bash
docker compose --profile demo run --rm seed
```

The mixed load test (the per-IP limits off: 300 travellers from one address), with an editor's change at 20 s and a rolling restart at 30 s:

```bash
COMPOSE_RATE_LIMIT_ENABLED=false docker compose up -d
```

```bash
DB="postgresql+asyncpg://roamready_api_user:$(grep '^POSTGRES_PASSWORD=' .env | cut -d= -f2-)@127.0.0.1:5450/roamready_db" && PYTHONPATH=. .venv/bin/python -m scripts.load_mixed --db-url "$DB" --users 300 --duration 60 --edit-at 20 --restart-at 30
```

After editing `deploy/nginx/nginx.conf` (the `-c` matters: the config isn't at nginx's default path):

```bash
docker compose exec proxy nginx -t -c /etc/nginx/conf.d/nginx.conf
```

```bash
docker compose exec proxy nginx -c /etc/nginx/conf.d/nginx.conf -s reload
```

Stop (the data and the packs stay in the volumes):

```bash
docker compose down
```

---

## Deployment (AWS EC2)

Runs on the same EC2 instance as SpendWise and the other APIs: one Nginx site with HTTPS, one path per API. This API lives at **`https://<domain>/roamready/`**, as the `roamready-api` systemd service on `127.0.0.1:8010`, with the arq worker as `roamready-worker`, the server's own Redis and a Neon database with PostGIS. One-time setup is `deploy/ec2/setup_server.sh`; after that every deploy (migrations, then the catalog and its packs from `content/`) is one command from your Mac:

```bash
ssh spendwise-ec2 'sudo bash /opt/roamready/roamready-api/deploy/ec2/deploy.sh'
```

Steps, the Neon URL change for asyncpg, the pack URLs, your first admin (`scripts.set_role`) and push notifications: **[docs/DEPLOY_EC2.md](docs/DEPLOY_EC2.md)**.

---

## API (Phases 1–8)

All under `/api/v1`.

| Method | Path | Login | What |
| --- | --- | --- | --- |
| POST | `/auth/register` | no | name + email + password → 201 (409 `EMAIL_TAKEN`) |
| POST | `/auth/login` | no | form `username`/`password` (+ `X-Installation-ID`) → tokens |
| POST | `/auth/refresh` | no | rotate the refresh token |
| POST | `/auth/logout` | no | end this login, forget its device |
| GET / PATCH | `/me` | yes | your account / your display name |
| GET / PUT / DELETE | `/me/devices/...` | yes | the installations you're logged in on (+ push token, used from Phase 4) |
| GET / PATCH | `/settings` | yes | `timeZone`, `distanceUnit` (KM / MI), `collaboratorAlerts` (Phase 4), `tripReminders` (Phase 5) |
| POST | `/me/deletion` | yes | `{password}` → 204; shared trips pass to an editor (Phase 4) |
| GET | `/cities` | no | every city, A to Z, with `placeCount` and `version` |
| GET | `/cities/{cityId}` | no | one city |
| GET | `/cities/{cityId}/places` | no | its places, best rated first; `?category=FOOD` |
| GET | `/places/{placeId}` | no | one place |
| GET | `/places/nearby` | no | `?lat=&lng=&radiusM=2000&category=&limit=20` → places nearest first, with `distanceM` and `cityName` (Phase 2) |
| GET | `/cities/locate` | no | `?lat=&lng=` → `{match: INSIDE / NEARBY / NONE, city, distanceM}` (Phase 2) |
| GET | `/search` | no | `?q=eifel&lat=&lng=&limit=10` → `{query, cities, places}` with a `score`; typos and accents are fine (Phase 2) |

**Your data (Phase 3), login needed, never cached:**

| Method | Path | What |
| --- | --- | --- |
| POST | `/me/sync/push` | up to 100 operations (`SAVE_PLACE`, `CREATE_TRIP`, `ADD_STOP`, `MOVE_STOP`, ...), each answered `APPLIED` or `REJECTED` + a reason |
| GET | `/me/sync/pull` | `?cursor=&limit=200` → `{changes: [{entity, id, deleted, record}], cursor, hasMore}` |
| GET | `/me/saved-places` | your saved places, newest first |
| GET | `/me/trips` | every trip you're in, with `role`, `stopCount`, `visitedCount`, `memberCount`, and (Phase 5) `status`, `dayCount`, `currentDay` |
| GET | `/me/trips/{tripId}` | one trip, its stops in order, and its members |

**Shared trips (Phase 4):** who may do what is in brackets; strangers always get 404.

| Method | Path | What |
| --- | --- | --- |
| POST | `/me/trips/{id}/invites` | (owner) `{role, maxUses, expiresInDays}` → 201 `{token, url}`, shown once |
| GET | `/me/trips/{id}/invites` | (owner) the links that still work |
| DELETE | `/me/trips/{id}/invites/{inviteId}` | (owner) revoke |
| POST | `/invites/preview` | `{token}` → trip, city, inviter, role |
| POST | `/invites/accept` | `{token}` → `{tripId, role, alreadyMember}` |
| GET | `/me/trips/{id}/members` | (member) owner first, then by joining date |
| PATCH | `/me/trips/{id}/members/{userId}` | (owner) `{role}`; `OWNER` hands the trip over |
| DELETE | `/me/trips/{id}/members/{userId}` | (owner) remove someone |
| POST | `/me/trips/{id}/leave` | (editor, viewer) leave |
| GET | `/me/trips/{id}/activity` | (member) `?before=&limit=30` → newest first, each with a `text` |

**Trip planning (Phase 5):**

| Method | Path | What |
| --- | --- | --- |
| GET | `/me/trips/{id}/route` | (member) `?day=` → stops in order, legs, totals (`distanceM`, `walkingM`, `walkingMinutes`) |
| POST | `/me/trips/{id}/optimize` | (owner, editors) `{dayIndex?, startStopId?}` → `order`, `before`, `after`, `savedM`, MOVE_STOP `operations` |
| POST | `/me/trips/{id}/split-days` | (owner, editors) → `days`, SET_STOP_DAY + MOVE_STOP `operations` (409 `TRIP_HAS_NO_DATES`) |

New push operations: `SET_TRIP_DATES` (`startDate` / `endDate`, both or neither, ≤ 30 days), `SET_STOP_DAY` (`dayIndex` or null), `SET_STOP_NOTE`, and an optional `visitedAt` on `SET_STOP_VISITED`. The proposals change nothing: the app adds an `opId` to each proposed operation and pushes them.

Viewers can't push trip changes (`INSUFFICIENT_ROLE`); only the owner can `DELETE_TRIP`. The pull includes other members' edits, `MEMBER` changes, and a `TRIP` with `deleted: true` for a trip you're no longer in (drop its stops and members too).

```json
POST /api/v1/me/sync/push
{"operations": [
  {"opId": "6f1c…", "type": "CREATE_TRIP", "tripId": "9b2e…", "cityId": "lisbon", "title": "Lisbon weekend"},
  {"opId": "a83d…", "type": "ADD_STOP", "stopId": "c41a…", "tripId": "9b2e…", "placeId": "belem-tower", "sortKey": "V"}
]}
→ {"results": [{"opId": "6f1c…", "status": "APPLIED"}, {"opId": "a83d…", "status": "APPLIED"}]}
```

**Offline city packs (Phase 6, public):**

| Method | Path | What |
| --- | --- | --- |
| GET | `/packs/manifest` | `{format, packs: [{cityId, cityName, version, sha256, url, bytes, gzipBytes, placeCount, builtAt}]}`; ETag + 304, `max-age=60` |
| GET | `/packs/{cityId}` | 302 to the city's current pack file (503 `PACK_NOT_READY` + `Retry-After` before its first build) |
| GET | `/static/packs/{file}` | outside `/api/v1`: the gzipped pack, `Cache-Control: public, max-age=31536000, immutable` |

A pack is `{"format": 2, "city": <GET /cities/{id}>, "places": <GET /cities/{id}/places>}`. The app compares each `sha256` with the pack it holds, downloads only the different ones, gunzips, and checks the SHA-256 of the JSON before saving it.

**Catalog admin (Phase 6, role EDITOR or ADMIN; travellers get 403):**

| Method | Path | What |
| --- | --- | --- |
| GET | `/admin/cities` | every city, retired ones too, with `version`, `editedAt` and its current `pack` |
| GET / PATCH | `/admin/cities/{id}` | `ETag` on GET; PATCH needs `If-Match` (428 without, 412 if stale): name, country, description, imageUrl, travelTips, timeZone, latitude, longitude, bounds |
| GET / POST | `/admin/cities/{id}/places` | all its places (retired ones too) / add one (201; 409 `PLACE_ID_TAKEN`) |
| GET / PATCH | `/admin/places/{id}` | `ETag` / `If-Match`; any field, and `status` ACTIVE ↔ RETIRED (409 `LAST_PLACE`) |
| GET | `/admin/audit` | `?cityId=&before=&limit=30` → newest first: who, what, `changes` `{field: {from, to}}`, the city's version |

Every change is checked with the content files' rules (422 `CONTENT_RULES` with an `errors` list), bumps the city's version and the catalog version, writes one audit row, and queues that city's pack build. Sending the values a row already has changes nothing.

**OpenStreetMap imports and moderation (Phase 7, role EDITOR or ADMIN):**

| Method | Path | What |
| --- | --- | --- |
| POST | `/admin/imports` | **ADMIN only**: `{cityId}` → 202, a QUEUED run (409 `IMPORT_IN_PROGRESS` if the city has one open, 409 `CITY_RETIRED`) |
| GET | `/admin/imports` | `?cityId=&limit=20` → newest first: status (QUEUED, RUNNING, SUCCEEDED, FAILED), `attempts`, `stats`, `error` |
| GET | `/admin/imports/{id}` | one run; poll it after the POST |
| GET | `/admin/candidates` | `?cityId=&status=NEW\|DUPLICATE\|APPROVED\|REJECTED\|MERGED&before=&limit=30` → `{items, nextBefore}` (newest first) |
| GET | `/admin/candidates/{id}` | `osmRef`, `osmUrl`, name, category, position, the kept `tags`, and `match` (the catalog place it may duplicate: `similarity`, `distanceM`) |
| POST | `/admin/candidates/{id}/approve` | `{description, imageUrl, rating}` (+ optional `id`, `name`, `category`, `ignoreDuplicate`, `note`) → a new place, `source: OSM`; 409 `CANDIDATE_IS_DUPLICATE` unless `ignoreDuplicate` |
| POST | `/admin/candidates/{id}/reject` | `{note?}` |
| POST | `/admin/candidates/{id}/merge` | `{placeId?, note?}`: links the OSM element to an existing place (default: its `match`); the place's data stays ours (422 `MERGE_TARGET_REQUIRED`, 409 `PLACE_ALREADY_LINKED`) |

A candidate is decided once (409 `CANDIDATE_ALREADY_REVIEWED`). Approve and merge are catalog edits like any other: the content rules, a new city version, an audit row, a pack build. Places from OpenStreetMap carry `"attribution": "© OpenStreetMap contributors"` in every place response and in the packs (the ODbL licence asks for it); the team's own places have `null`.

Nearby, locate and search answer with `Cache-Control: private, max-age=60` (they depend on where you are) and share a limit of 120 requests a minute per IP address (429 with `Retry-After` beyond it).

Plus `GET /health` (liveness) and `GET /ready` (readiness), outside `/api/v1`.

**Phase 8** adds no endpoints, but makes the contract stricter:
- a boolean must be `true` / `false` (not `0`), a date or time a string (not a number), a coordinate or rating a number (not `false`);
- integer ids and `before=` cursors above 2^63 − 1 are a 422;
- `q` is at most 100 characters;
- every response carries `X-Trace-Id`.

Through nginx (Docker), pack files come from `/static/packs/` on disk, and the manifest and the public catalog may come from nginx's cache (`X-Cache-Status`).

**Errors** always have one shape: `{"detail", "code", "requestId"}`, plus `errors` for `VALIDATION_ERROR`.

**Timestamps** are ISO-8601 UTC with a `Z`; a trip's `startDate` / `endDate` are plain dates (`2027-05-12`) in the trip's city. **Coordinates** are decimal degrees (WGS 84, what GPS gives). **Distances** are always whole metres; `distanceUnit` only tells the apps how to show them.

---

## Project Structure

```text
roamready-api/
├── app/
│   ├── main.py                  the FastAPI app: middleware, error handlers, routers
│   ├── api/
│   │   ├── deps.py              dependency injection: DB session, current user, services
│   │   ├── params.py            BIGINT-safe ids and page cursors (Phase 8)
│   │   ├── router.py            all /api/v1 routers + their documented errors
│   │   └── routes/              auth, me, settings, catalog, geo (nearby, locate), search,
│   │                            trips (reads), sync (push, pull), sharing (Phase 4),
│   │                            planning (Phase 5), packs + admin_catalog (Phase 6),
│   │                            admin_ingestion (Phase 7), health
│   ├── core/                    config, database, errors, security, rate limits, logging,
│   │                            middleware, the clock, HTTP caching (http_cache.py),
│   │                            queue.py (Redis / arq) and push.py (FCM / log) (Phase 4),
│   │                            resilient_http.py: retries, backoff, circuit breaker (Phase 7),
│   │                            tracing.py: OpenTelemetry (Phase 8)
│   ├── domain/
│   │   ├── content.py           the content files' rules (pure: no DB, no HTTP)
│   │   ├── geo.py               haversine distance in plain Python
│   │   ├── fractional_index.py  sort keys for stop order (pure)
│   │   ├── activity.py          the words of trip activity and pushes (pure)
│   │   ├── trip_days.py         dates and "today" in the city's clock (Phase 5)
│   │   ├── route_planning.py    distances, walking estimate, exact / 2-opt + Or-opt, split-days (Phase 5, 7)
│   │   ├── reorder.py           the fewest MOVE_STOPs for a new order (Phase 5)
│   │   ├── packs.py             canonical JSON, SHA-256, reproducible gzip, file names (Phase 6)
│   │   └── osm.py               OpenStreetMap elements → places: query, names, categories, collapsing (Phase 7)
│   ├── integrations/
│   │   └── overpass.py          the PlaceSource interface, the Overpass client and a fake (Phase 7)
│   ├── jobs/                    the arq worker: trip pushes (Phase 4), trip reminders (Phase 5, cron),
│   │                            pack builds + the hourly refresh (Phase 6),
│   │                            imports + the weekly cron + resuming stuck runs (Phase 7)
│   ├── models/                  SQLAlchemy tables; geo.py = the PostGIS column type;
│   │                            trip.py + sync.py = your data, the change log and its triggers;
│   │                            sharing.py = members, invites, activity;
│   │                            catalog_admin.py = city packs and the audit log (Phase 6);
│   │                            ingestion.py = import runs and place candidates (Phase 7)
│   ├── repositories/            queries for users, refresh tokens, devices
│   ├── schemas/                 request/response shapes (camelCase JSON)
│   └── services/                auth, account, devices, catalog reads, catalog import,
│                                geo (nearby, locate), search, trips, sync_push, sync_pull,
│                                trip_access (THE permission check), sharing, trip_notify,
│                                push_delivery, planning (Phase 5), pack_builder,
│                                pack_service, catalog_admin (Phase 6),
│                                ingestion (runs, staging, duplicates), moderation (Phase 7)
├── alembic/                     migrations
├── content/cities/*.yaml        THE CATALOG: one file per city
├── scripts/                     import_content, seed_demo_data, set_role, measure_geo, measure_packs, check_fcm,
│                                fuzz_api + fuzz_baseline.json, load_mixed (Phase 8)
├── var/packs/                   the built city packs (gitignored; in Docker: the `packs` volume)
├── Dockerfile                   the API and worker image (Phase 8)
├── docker-compose.yml           the whole stack: db, redis, jaeger, migrate, catalog, api ×2, worker, proxy
├── deploy/nginx/nginx.conf      the pack CDN, the cache rules, the load balancer
├── deploy/ec2/                  AWS EC2: setup_server.sh, deploy.sh, run.sh, systemd units (API + worker),
│                                Nginx files, secrets template
├── tests/                       pytest, against a real PostgreSQL + PostGIS test database;
│                                fixtures/overpass_lisbon.json = a real, trimmed Overpass answer (Phase 7)
└── docs/                        ROADMAP, PHASE_N_SUMMARY, LEARNING_NOTES, DEPLOY_EC2
```

---

## One Request, Start to Finish: `GET /api/v1/cities/lisbon/places` with an ETag

1. **Middleware** (`app/core/middleware.py`) picks a request id.
2. **Routing:** FastAPI matches `routes/catalog.py::list_places` and validates `?category` against the `PlaceCategory` enum (an unknown value is a 422).
3. **Dependencies:** `CatalogServiceDep` gets a database session. There is no login: the catalog is public.
4. **`service.city_version("lisbon")`** sends ONE query: `SELECT id, content_version FROM cities WHERE id = 'lisbon' AND status = 'ACTIVE'`. If there is no row, the answer is a **404**, even if the phone sent a tag.
5. **The ETag** is built from the version: `"places-lisbon-all-v1-f1"`.
6. **It matches `If-None-Match`?** Then the answer is a **304** with no body. No second query and no JSON. Done.
7. **Otherwise** the service runs the second query (`... ORDER BY rating DESC, name, id`) and Pydantic turns the rows into camelCase JSON. The answer is a 200 with `ETag` and `Cache-Control: public, max-age=300`.
8. **Middleware** adds `X-Request-ID` and logs one line: `GET /api/v1/cities/lisbon/places 200 3.1ms`.

---

## PostGIS in Two Minutes

- **What it is:** an extension *inside* PostgreSQL. It adds the types `geometry`/`geography`, functions like `ST_Distance` and `ST_DWithin`, and the **GiST** spatial index. Python needs no package for it: we call its SQL functions.
- **`geography`, not `geometry`:**
  - `geometry` measures on a flat plane, in **degrees**. One degree of longitude is 111 km at the equator and 0 at the pole.
  - `geography` measures on the round Earth, in **metres**. That is the right one for "how far is it?".
- **Longitude comes first:** `ST_MakePoint(x = longitude, y = latitude)`. Swapping them is the classic bug. The content check and a test both guard against it.
- **One source of truth:**
  - `latitude`/`longitude` are plain columns.
  - `location` is a **generated column** that PostgreSQL computes from them, so they can never disagree.
  - Python never loads it (`deferred` + `raiseload`).
- **SRID 4326** = WGS 84, the GPS coordinate system.

```sql
-- Try it (psql -h localhost -d roamready_db):
SELECT p.name, round(ST_Distance(p.location, c.location)) AS metres_from_centre
FROM places p JOIN cities c ON c.id = p.city_id
WHERE c.id = 'lisbon';
```

### Phase 2: the three WHERE questions

| Question | SQL | Index |
| --- | --- | --- |
| What's within 2 km? | `WHERE ST_DWithin(location, :pt, 2000) ORDER BY ST_Distance(location, :pt)` | GiST on `places.location` |
| Which city am I in? | `WHERE ST_Covers(bounds, :pt) OR ST_DWithin(location, :pt, 50000) ORDER BY inside DESC, distance LIMIT 1` | GiST on `cities.bounds` |
| Find "eifel" | `WHERE roam_fold(:q) <% roam_fold(name) ORDER BY word_similarity(...) + near-me bonus DESC` | GIN trigram on `roam_fold(name)` |

At 1M places, nearby takes 1.1 ms with the index and 251 ms without; searching for a rare word takes 0.02 ms with the index and 843 ms without. `docs/PHASE_2_SUMMARY.md` has the full table, including the one case where the trigram index helps less.

```sql
-- Try it: what's within 3 km of Rossio, and how far?
SELECT name, round(ST_Distance(location, ST_SetSRID(ST_MakePoint(-9.1394, 38.7139), 4326)::geography)) AS m
FROM places
WHERE ST_DWithin(location, ST_SetSRID(ST_MakePoint(-9.1394, 38.7139), 4326)::geography, 3000)
ORDER BY m;

-- And why "eifel" finds the tower:
SELECT show_trgm('eifel'), word_similarity('eifel', 'eiffel tower');
```

---

## Design Decisions (Phase 1)

| Decision | Why |
| --- | --- |
| One merged catalog, the apps' ids kept | One content set; shared trips need places both apps know; saved data on phones keeps matching |
| `geography(Point, 4326)` as a generated column from lat/lng | Metres on the real Earth; plain numbers for the apps; the two can't drift apart |
| Retire, never delete | Trips and saved places (Phase 3) point at catalog rows |
| A version per city + one for the catalog | An edit in Rome doesn't invalidate Lisbon; Phase 6's packs are per city |
| An ETag from the version, not a hash of the body | The 304 path is one tiny query and builds no JSON |
| No in-memory cache (DevJourney had one) | Each answer is 1–2 indexed queries over a few dozen rows; HTTP caching handles repeats |
| Theme, auto-sync and cache expiry stay on the phone | They describe the device, not the person. Only `timeZone` and `distanceUnit` follow you |
| `role` (TRAVELLER/EDITOR/ADMIN) from the start | Phases 6–7 need it; adding a column later to a full `users` table is a bigger migration |
| Account deletion waits for Phase 4 | With shared trips, deleting an account means handing trips over first |

## Design Decisions (Phase 2)

| Decision | Why |
| --- | --- |
| A bounds BOX per city, written in the content file | Editors read four edges off any map; real boundary polygons can come with OSM in Phase 7 |
| Locate: inside a box first, then the nearest centre within 50 km | Standing in Lisbon near its edge you're IN Lisbon, even if another centre is closer; the airport still counts as "near" |
| `match` = INSIDE / NEARBY / NONE, always a 200 | Being between cities is normal, not an error; the app words the header differently |
| `ST_DWithin` + sort, not KNN, for nearby | With a radius the index already narrows the rows; KNN is for "nearest N, however far" |
| Trigram `word_similarity` at 0.5, set per transaction | Calibrated on the real names; transaction-local so it never leaks through the pool |
| `roam_fold()` = `lower(unaccent())` as an IMMUTABLE wrapper | `unaccent` is STABLE, so it can't be indexed directly; the wrapper is the standard recipe |
| A near-me bonus capped at 0.25 | Nearby wins ties; a clearly better match far away still wins |
| `private, max-age=60`, no ETag, for geo answers | The URL contains a position: a shared cache would store people's locations and rarely hit |
| One rate limit for nearby, locate and search | They're public and each costs a real query |
| `locate`, `nearby`, `search` can't be ids | They share paths with `/cities/{id}` and `/places/{id}` |

## Design Decisions (Phase 3)

| Decision | Why |
| --- | --- |
| The phone chooses the ids (UUIDs) | A trip made offline needs its id at once; no "temporary id → real id" step after syncing |
| Operations, not whole objects, in the push | A rename on one phone and a tick on another both survive; "last push wins" per field |
| One write path: the push | Online and offline go through the same rules; the REST endpoints only read |
| Rejections per operation, 422 only for malformed ones | A rule (Paris place in a Lisbon trip) refuses one operation; a broken app request refuses the push |
| opIds claimed with `ON CONFLICT DO NOTHING`, outcome stored | A retried push answers the same and applies nothing twice, even when both copies arrive at once |
| Lock the trip row for every stop change | "Max 100 stops" and "once per trip" hold under concurrency; different trips never wait for each other |
| Fractional sort keys, `COLLATE "C"`, rebalance past 24 characters | One row per move, no collisions between offline moves, keys stay short |
| Snapshots of places in saved places and stops | A retired or edited catalog place doesn't change a plan you made |
| Tombstones; delete wins | Other phones must hear about a deletion; editing a deleted trip is refused |
| The change log written by triggers | No code path can forget to log; a no-change update logs nothing |
| Pull cursor = (transaction id, log id), only below `xmin` | Rows appear in commit order, not id order; this cursor never skips a slow commit |

## Design Decisions (Phase 4)

| Decision | Why |
| --- | --- |
| The owner is a `trip_members` row too | "My trips" = my memberships; the member list shows everyone the same way |
| One `TripAccess` check, VIEW / EDIT / MANAGE | One place to get right; a sweep test covers every route × role |
| 404 for strangers, 403 `INSUFFICIENT_ROLE` for members | Don't reveal a trip exists; do explain a refusal to someone who can see it |
| Lock the trip, then read the membership | A removal and an edit by the removed person can't interleave |
| Only the owner manages people | Simple and predictable; editors plan, the owner decides who's in |
| Invite token: 256 random bits, stored as SHA-256 | A leaked table opens nothing; a fast hash is enough for an unguessable token |
| The token in the JSON body, not the URL path | Paths end up in access logs |
| Accepting twice, or as a member, uses nothing | Tapping the link again is harmless |
| Removed members are tombstones | Their phones and the others' must hear about it |
| `TRIP_ACCESS` (user scope) next to `MEMBER` (trip scope) | A removed member can't read the trip scope; a new member's cursor is past the trip's history |
| Joining sends the trip's current state | Replaying history older than your cursor is impossible; the state is what you need |
| Activity written with the change, in the same savepoint | A refused operation leaves no history; history can't disagree with the data |
| Coalesced pushes: one job id per trip per 5-minute window | Twelve edits, one notification |
| The push job reads activity + a bookmark, not its arguments | Duplicate or lost jobs can't double-send or lose news |
| Best-effort enqueue | Redis down = no push, never a failed edit |
| Deletion in one transaction, not a job | The data is small and bounded; the hand-over must happen together with the deletion |
| Heir = the longest-standing EDITOR; viewers-only = delete | Editors already plan the trip; viewers were only reading it |

## Design Decisions (Phase 5)

| Decision | Why |
| --- | --- |
| Trip dates are `DATE`s in the city's calendar | An instant would show a different "12 May" on phones in different zones; only "is it today?" needs a zone, the city's |
| Stops get a day NUMBER (`day_index`), not a date | Moving the trip changes 1 row, not every stop |
| Shortening a trip unschedules the stops past its end | "Day 5" of a 3-day trip is nonsense; the trigger syncs the server's own change |
| `status` / `currentDay` only in REST reads, not in the pull | They change at midnight with no edit; a synced copy would go stale |
| Optimize and split-days PROPOSE operations; the app pushes them | One write path: checks, locks, history, push, offline outbox and Undo all keep working |
| Exact up to 8 stops; above that nearest neighbour + 2-opt + Or-opt (changed in Phase 7) | A normal day is 8 stops or fewer: the best order in ~1.5 ms. Above, TSP is NP-hard: the heuristic was exact on 397 of 400 seeded trips (worst 2.7 % longer), 100 stops in ~37 ms, never worse than your own order |
| Haversine in Python for /route and /optimize | n² pairs for the optimizer; ~0.5 % from PostGIS, far below the 30 % walking guess; one formula for both answers |
| Walking = straight line × 1.3 at 4.8 km/h, shown as "~" | An honest estimate without a routing engine |
| Split-days: route first, cluster second, balanced by count | Consecutive pieces of a short route are neighbourhoods, already in walking order |
| The fewest moves via the longest increasing subsequence | Fewer operations, history lines and changes on every phone |
| Proposals need EDIT | A viewer couldn't push them; 403 up front hides the button |
| Reminder: a cron every 15 minutes, not a job per trip | Jobs per trip go stale when dates change; half-hour zones exist |
| A `trip_reminders` claim row per (trip, start date) | Exactly once across runs and workers; new dates remind again; not a trips column, so phones don't pull bookkeeping |
| `visitedAt` from the phone, clamped to now | Offline-first: ticked at 10:15, pushed at 20:00; a wrong clock can't write the future |
| The operation hash leaves out nulls | Old operations' retries still match after an optional field was added |

## Design Decisions (Phase 6)

| Decision | Why |
| --- | --- |
| One pack per city, the API's own JSON inside | Phones download only the cities they want; the apps parse it with the DTOs they already have |
| The file name holds the SHA-256 of the content | A new content is a new URL, so the file can be cached for a year (`immutable`) and never needs invalidating |
| Canonical JSON (sorted keys, no spaces) and gzip with `mtime=0` | The same data gives the same bytes: a rebuild never makes phones download again |
| The hash is of the JSON, not the gzip file | The phone checks what it will store, whatever compression a future build uses |
| No lock around building: temp file + `os.replace`, `ON CONFLICT DO NOTHING` | Two builders produce identical bytes; the rename is atomic; running twice is only wasted work |
| One `REPEATABLE READ` snapshot for the city and its places | A pack can never mix an edit's new city with its old places |
| The manifest: an ETag from its content, `max-age=60` | A repeat sync is one 304; a minute is the longest a phone waits for an edit |
| Replaced packs kept 7 days; an unreferenced file needs 1 hour before deletion | A phone mid-download still finishes; a file written just before its row is committed isn't deleted |
| A 302 from `/packs/{cityId}` to the file, with a short max-age | A stable link for humans and tools; the file itself stays immutable |
| Admin edits need `If-Match` (428 / 412) | Two editors can't silently overwrite each other (optimistic concurrency: no locks held while someone types) |
| The import's advisory lock is the "one catalog writer" lock | An edit and an import never interleave their version numbers |
| Each edit is checked with the content files' rules | A place can't land 400 km away through the API any more than through YAML |
| Version bump + audit row in the edit's transaction, the build queued after the commit | No audit gap; the worker never builds from data that isn't committed |
| The import skips edited cities; `--force` overwrites; matching files hand them back | A deploy never silently undoes an editor's fix, and copying the fix into the YAML ends the exception |
| Retiring places, never deleting them | Saved places and trip stops keep pointing at a real row; it can be restored |
| An hourly `refresh_packs` cron | Catches a build lost while Redis or the worker was down |

## Design Decisions (Phase 7)

| Decision | Why |
| --- | --- |
| A `PlaceSource` interface; Overpass and a fake behind it | The jobs don't know where places come from; tests and offline work use the fake; another provider is one class |
| Candidates are STAGED; an editor decides | OSM has no descriptions, photos or ratings, and its tags are uneven: a lead for a person, not a page in the guide |
| Only elements with a `name` and a `wikidata` tag, the most notable 150 | Notable sights, not every bench; a queue an editor can actually finish |
| Retries with exponential backoff and FULL jitter, at least `Retry-After` | Spreads retries out instead of every worker hammering at the same second; the server's wish is respected |
| `Retry-After` over 2 minutes: give up (`RetryLaterError`), don't sleep | A worker is never blocked for an hour; the run fails with the reason and the next one tries |
| A circuit breaker (5 failures → open for 5 minutes, then one trial) | A service that's down isn't hammered by every job; jobs fail fast while it recovers |
| Only 429 / 5xx / timeouts are retried and counted against the breaker | A 400 means OUR request is wrong: retrying can't help, and the service is up |
| One request at a time per worker, at least 1 s apart | Overpass is a free, shared service with a fair-use policy; politeness is a requirement, not an option |
| No transaction open during the HTTP call | A 45-second fetch must not hold a database connection or locks |
| A lease (`heartbeat_at`) + `attempts` as a fencing token | A crashed run is taken over after 10 minutes; a slow worker that lost its lease notices at its next heartbeat and stops |
| Stage in batches of 50, each committed; an upsert on `osm_ref` | A crash loses at most one batch; running again updates, never duplicates; decided candidates are never touched |
| One open run per city: a partial unique index | Two clicks, or a click and the cron, can't start two imports; the database says so, not a check-then-insert |
| Duplicates: the same OSM element, or a name similarity ≥ 0.5 within 150 m, in one SQL query | `pg_trgm` + `ST_DWithin` on indexes; every OSM name (`name`, `name:en`, `int_name`) is compared, so "Torre de Belém" finds "Belém Tower" |
| Approve goes through the admin catalog's write path | The same content rules, version bump, audit row and pack build as a hand edit: no second, weaker door into the catalog |
| Merge links the OSM element, keeps our data (`source` stays MANUAL) | Next week's import knows the element; our hand-written description isn't replaced or credited to OSM |
| `attribution` on each OSM place, in the API and the packs | The ODbL asks for credit wherever the data is shown; a phone offline still has it |
| Pack format 2, and the manifest lists only the current format | A worker still running old code can build old-format packs; the manifest must never point a new app at them |
| Starting an import is ADMIN only; reviewing is EDITOR | It calls a third party's service on our behalf; reviewing is everyday editorial work |

---

## Design Decisions (Phase 8)

| Decision | Why |
| --- | --- |
| nginx serves the pack files from a shared volume, never the API | Content-addressed files are static: `sendfile` from disk, `immutable`, no Python involved. Production: object storage + a CDN, the same rule |
| nginx caches only what the API marks `public`, for as long as it says | One source of truth for freshness; `private` answers (yours, or where you are) are never stored |
| nearby and locate have their own uncached location, written first | They look like catalog paths; regex locations match in order |
| Stampede lock + stale-while-revalidate on the cache | 300 phones and an expired manifest = one request to the API; nobody waits for the refresh (measured: 0) |
| `X-Forwarded-For` OVERWRITTEN with `$remote_addr` | Appending let any client choose its IP, and so its rate limit (found and tested) |
| Pool 20 + overflow 0 per replica | Overflow connections churn (closed on return, reopened on the next burst): 83 new sessions in 30 s and a 1.2 s p95. Same total, no churn |
| `fail_timeout=3s`; the deploy waits for nginx to trust a replica again | With the default 10 s, a rolling restart left nginx with NO live upstream: 753 × 502. After: 0 |
| `imresamu/postgis` instead of `postgis/postgis` | The official image is amd64-only; this one is the same build for arm64 (Apple Silicon) too |
| Tracing off by default, query strings dropped | No exporter needed for development or tests; nearby's `?lat=&lng=` is a traveller's location |
| The trace context in the job's kwargs | A request and the job it queued are one trace, even across processes |
| Strict booleans, dates and numbers in requests | A phone never means `0` by `false`; accepting it hides client bugs (found by the fuzzer) |
| The Field first, validators last, in every `Annotated` | Otherwise Pydantic writes raw `ge` / `le` keys or drops `pattern`: the schema, the contract, was wrong |
| A fuzz baseline file | Schemathesis doesn't know the business rules; what we read and accepted is written down, everything else fails the run |
| The load test signs its own tokens and seeds in SQL | 300 logins would measure Argon2 and the login limit, not the app |

---

## Exercises

1. Add `Porto` to `content/cities/` with two places, run `scripts.import_content`, and watch `/cities` change its ETag while `/cities/lisbon/places` keeps its old one.
2. Put a place's latitude and longitude the wrong way round and run `import_content --check`. Read the error.
3. In psql, find the two places in the whole catalog that are closest to each other, using `ST_Distance` on a self-join. (Phase 2 does this kind of query with an index.)
4. Why does `GET /cities/kyoto` answer 404 instead of 304 for a retired city, even with `If-None-Match: *`? (Read `routes/catalog.py`.)
5. (Phase 2) Run `scripts.measure_geo --places 200000`, then change the nearby query to `ST_Distance(...) < 2000` in `geo_service.py` and run `EXPLAIN ANALYZE` on it in psql. What changed in the plan?
6. (Phase 2) In psql, find the `word_similarity` of your own typos of "Sagrada Família". Which ones fall under 0.5, and why?
7. (Phase 2) Add a Hypothesis rule: `nearby` with a bigger radius never returns FEWER places than with a smaller one.
8. (Phase 3) Log in as the demo traveller in `/docs`, pull, then push a `MOVE_STOP` that puts Gulbenkian first (which key goes before "V"?). Pull again with your cursor.
9. (Phase 3) In two psql windows, reproduce `test_a_slow_commit_is_never_skipped` by hand: `BEGIN; INSERT INTO trips ...` in one, insert and commit in the other, then `SELECT pg_snapshot_xmin(pg_current_snapshot()), txid, id FROM change_log`.
10. (Phase 3) Remove `.with_for_update()` from `_lock_live_trip` and run `pytest -k racing`. Then read the `slow_add_stop` fixture and explain why it's needed.
11. (Phase 4) Log in as `demo@` and `friend@` in two `/docs` tabs. As the friend, push a `RENAME_TRIP` for "Lisbon weekend"; as the demo, pull and read `GET /me/trips/{id}/activity`. Then make the friend a VIEWER and push again. Which reason do you get?
12. (Phase 4) In `app/services/trip_access.py`, change `if lock:` to `if False:` and run `pytest tests/test_shared_trips_concurrency.py`. Read the `AccessGate` docstring: why does the test fail every time now, instead of 1 run in 3?
13. (Phase 4) In psql, `SELECT entity, entity_key, user_id IS NOT NULL AS user_scope FROM change_log ORDER BY id DESC LIMIT 6` after someone joins a trip. Which row does the joiner's pull read, and which do the others' pulls read?
14. (Phase 5) As the demo traveller, call `POST /me/trips/{id}/optimize` on "Lisbon weekend", then `split-days`. Push the proposed operations (add an `opId` to each) and call `split-days` again. Why does it now propose nothing?
15. (Phase 5) In `route_planning.optimize_order`, return `nearest_neighbour(matrix, start)` without 2-opt and run `pytest tests/test_route_planning.py`. Which property fails first, and on what kind of input?
16. (Phase 5) Make a Tokyo trip that starts tomorrow (in Tokyo). At what UTC time will the worker send its reminder? Check with `reminder_instant` in a Python shell, then watch the worker's log.
17. (Phase 6) Build the packs twice (`scripts.import_content`), then `shasum var/packs/*`. Now remove `mtime=0` from `app/domain/packs.py::compress`, wait a second and build again. What happens to the file names, and why would every phone notice?
18. (Phase 6) As `editor@roamready.app`, `GET /admin/places/belem-tower`, then PATCH its rating twice with the SAME `If-Match`. Read the 412 and explain what the app should do next. Then check `GET /packs/manifest` with the old ETag.
19. (Phase 6) Edit Lisbon through the admin API, then run `scripts.import_content`. Copy the edit into `content/cities/lisbon.yaml` and run it again. What do the two runs print, and why is the second one not a new version?
20. (Phase 6) Run `scripts.measure_packs`. With ETags, why does "before" already get the repeat sync down to 0 bytes, and what do packs still win? Work out both columns for 300 cities.
21. (Phase 7) In `tests/test_resilient_http.py`, change `backoff_delay` to return the ceiling with no jitter and run the tests. Which test notices? Then explain what happens when 50 workers all retry a 503 at 2, 4, 8 s exactly.
22. (Phase 7) As `admin@roamready.app`, start an import of Porto with `OSM_PROVIDER=fake` and then for real. Read `GET /admin/imports/{id}`: which `stats` line tells you how many sights didn't make the top 150, and how would you change the query to get fewer?
23. (Phase 7) Run the duplicate query (`MARK_DUPLICATES_SQL` in `app/services/ingestion.py`) by hand in psql for "Torre de Belém". Then lower the threshold to 0.3: what new matches appear, and which of them are wrong?
24. (Phase 7) In `ingestion._heartbeat`, remove `ImportRun.attempts == attempt` from the UPDATE and run `pytest -k lease`. Explain what a fencing token protects against that the lease alone doesn't.
25. (Phase 7) Remove the `.where(CityPack.format == PACK_FORMAT)` from `latest_packs_statement` and run `pytest tests/test_packs.py`. Describe the deploy in which this bug would reach real phones.
26. (Phase 8) With the stack up, `curl -i localhost:8090/api/v1/packs/manifest` three times, then wait 61 s and once more. Read `X-Cache-Status` each time. Then find the same requests in `docker compose logs proxy`: which ones reached the API?
27. (Phase 8) In `deploy/nginx/nginx.conf`, change the X-Forwarded-For line back to `$proxy_add_x_forwarded_for` and reload. Log in 25 times with a different `X-Forwarded-For` each time. Do you ever get a 429? Put the line back.
28. (Phase 8) In `app/schemas/admin.py`, move `NotABoolean` before `Field(ge=-90, le=90)` in `Latitude` and run `pytest tests/test_fuzz_findings.py`. Then look at `/openapi.json`: what did the latitude's schema become?
29. (Phase 8) Set the API's `DB_MAX_OVERFLOW` back to 10 (and the pool to 10), run the load test, and count new connections in `SELECT count(*) FROM pg_stat_activity` every second. Then find a slow request's trace in Jaeger: which span is slow?
30. (Phase 8) Remove `fail_timeout=3s` from the upstream (the default is 10 s) and set `NGINX_TRUST_SECONDS = 0` in `scripts/load_mixed.py`. Run with `--restart-at 30`. How many 502s, and in which seconds of the timeline?
