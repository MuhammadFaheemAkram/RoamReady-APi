# RoamReady API Roadmap

**Project:** the backend for the RoamReady travel-guide apps.
- Android: `~/AndroidStudioProjects/RoamReady`
- iOS: `~/BitFuse/iOS/RoamReady`

**Stack:** async FastAPI, SQLAlchemy 2 with `AsyncSession` and asyncpg, Alembic, PostgreSQL 18 **with PostGIS 3.6** (Postgres.app already has it), Redis + arq (from Phase 4), pytest. It is the same stack as Evently, Momentum, ConnectHub and DevJourney.

**Ports (so nothing clashes with the other backends):**
- API: **8010**
- Redis: db **6** (tests use db 14)
- Docker (Phase 8): PostgreSQL on **5450**, nginx on **8090**

**Status:**
- Plan **approved on 2026-12-04** with every recommended decision (the list at the end of this file).
- **Phase 1 committed** (`1996e01`, 2026-12-04): PostGIS; accounts, devices, settings; the merged catalog (8 cities, 29 places) with per-city versions, ETags and 304s. See [PHASE_1_SUMMARY.md](PHASE_1_SUMMARY.md).
- **Phase 2 committed** (`01884dc`, 2026-12-04): city bounds; nearby, locate, trigram search with a near-me bonus; measured at 1M places; Hypothesis property tests. See [PHASE_2_SUMMARY.md](PHASE_2_SUMMARY.md).
- **Phase 3 committed** (`719dd73`, 2026-12-04): saved places, trips and stops; idempotent sync push with trip locks; a pull cursor below `xmin`. See [PHASE_3_SUMMARY.md](PHASE_3_SUMMARY.md).
- **Phase 4 committed** (`2b94e4d`, 2026-12-04):
  - shared trips: members with roles, invite links stored as hashes, hand-over, remove, leave;
  - one `TripAccess` check for every route and sync operation (a sweep test of every route × role);
  - the pull delivers shared trips, member changes, a whole trip on join and its removal on leave;
  - trip activity; the first worker (Redis + arq), with coalesced pushes behind `PUSH_PROVIDER=log`;
  - `POST /me/deletion` with the hand-over to the longest-standing editor;
  - concurrency tests: two editors offline pushing at once, removal vs edit.

  289 tests. The RoamReady Firebase files arrived with Android 7B (project `roamready-1a9b6`). See [PHASE_4_SUMMARY.md](PHASE_4_SUMMARY.md).
- **Phase 5 committed** (`5eb2ccf`, 2026-12-04):
  - trip dates in the city's calendar, stop days, notes, `visitedAt`; shortening a trip unschedules the stops past its end;
  - `/route`, `/optimize` (nearest neighbour + 2-opt, the fewest MOVE_STOPs) and `/split-days` (route first, cluster second), all as proposals the app pushes;
  - the trip-start reminder: an arq cron every 15 minutes, 18:00 in the city, claimed once per start date;
  - Hypothesis properties for the algorithms, with a brute-force check on small trips.

  362 tests. See [PHASE_5_SUMMARY.md](PHASE_5_SUMMARY.md).
- **Phase 6 committed** (`9892ae6`, 2026-12-04):
  - offline city packs: canonical JSON → SHA-256 → reproducible gzip → `var/packs/<city>.<hash16>.json.gz`, built only when the city's content version (or the pack format) is new; no lock needed;
  - `/packs/manifest` (content ETag, 304, `max-age=60`), `/packs/{cityId}` (302) and immutable pack files;
  - the admin catalog for EDITOR/ADMIN: `If-Match` (428/412), the content files' rules, version bumps, an audit log, a pack build queued after each commit;
  - the import skips cities an editor changed (`--force` overwrites) and hands them back once the files match;
  - the worker: `build_pack` jobs and an hourly `refresh_packs` cron (catches missed builds, removes packs replaced 7+ days ago);
  - measured (`scripts/measure_packs.py`): packs are 43 % of the JSON; a repeat "Sync all" goes from 9 requests to 1 (304); one changed city: 2 requests.

  396 tests. See [PHASE_6_SUMMARY.md](PHASE_6_SUMMARY.md).
- **Phase 7 committed** (`eb1be90`, 2026-12-04):
  - OpenStreetMap places through the Overpass API, behind a `PlaceSource` interface (a fake for tests and offline work);
  - a resilient client: timeouts, backoff with full jitter, `Retry-After`, a circuit breaker, one request at a time;
  - import runs as arq jobs (a lease, a fencing token, batches of 50 committed and upserted), a weekly cron and a resume cron;
  - duplicates in one SQL query (same OSM element, or trigram similarity ≥ 0.5 within 150 m); approve / reject / merge for editors, through the admin catalog's write path;
  - ODbL attribution on OSM places (API + packs, pack format 2); the manifest lists only the current pack format (a rolling-deploy bug found in the live check);
  - sabotage tests on a recorded real answer: a 429 storm, timeouts, nonsense, a crash mid-run; no network in tests (respx);
  - the Phase 5 optimizer: exact up to 8 stops, Or-opt above (a Hypothesis counterexample showed 2-opt alone could be 14 % off).
  - live: Lisbon in ~40 s and 1 request: 547 fetched, 150 staged, 3 duplicates found (all correct).

  474 tests. See [PHASE_7_SUMMARY.md](PHASE_7_SUMMARY.md).
- **Phase 8 committed** (`c315074`, 2026-12-04):
  - Docker Compose on Colima: PostGIS (`imresamu/postgis`: the official image is amd64-only), Redis, API ×2, the worker, Jaeger, and nginx as the pack CDN + cache + load balancer;
  - OpenTelemetry (off by default): requests, SQL, Redis, jobs and the Overpass calls in one trace; query strings (locations) dropped;
  - Schemathesis over every operation: 32 failures (7 BIGINT 500s, lax booleans / dates / numbers, schema mismatches) fixed; 5,469 cases clean; a 13-entry baseline;
  - the mixed load test: 300 travellers, 286 req/s, 0 errors; nginx answered 100 % of pack, manifest and catalog requests alone;
  - a rolling restart with 0 dropped requests (the first run: 753 × 502, nginx's `fail_timeout`);
  - nearby at 1M places in the Docker PostGIS: 2.1 ms with the GiST index, 452 ms without;
  - found and fixed: `X-Forwarded-For` spoofing past the rate limits; connection-pool churn (pool 20 + overflow 0).

  499 tests. See [PHASE_8_SUMMARY.md](PHASE_8_SUMMARY.md).
- **Android 7A committed** (2026-12-04, RoamReady Android `8617956`): sign-in and a session gate; the catalog from city packs only (manifest `If-None-Match`, SHA-256 checked); saved places and trips through an outbox of operations + a pull cursor (WorkManager); Room v2 migration that keeps v1's data and queues it; rename / delete / reorder (Kotlin port of the sort keys, checked against 311 vectors from this repo's code). 53 JVM + 34 device tests. Live check passed: v1 data uploaded at the first sign-in, 8 packs downloaded then 304, an offline delete sent within 5 s of reconnecting. See the app's docs/PHASE_7A_SUMMARY.md.
- **Android 7B committed** (2026-12-04, RoamReady Android `07aadd5`): invite links (share sheet, `roamready://invite`, preview, join), roles, leave, activity; trip dates/days/notes; the route computed on the phone (matches `/route` to the metre); Optimize and Split into days applied as outbox operations; Open in Maps; Near me with an offline fallback; account settings; FCM. Room v3 (`MIGRATION_2_3` resets the pull cursor). 76 JVM + 40 device tests. Live check passed, real push included: Firebase project `roamready-1a9b6` (files added 2026-12-04, gitignored), `PUSH_PROVIDER=fcm`; a collaborator's change reached the emulator as "Demo Friend added Colosseum", and the tap opens the trip (MainActivity is singleTask: with singleTop the tap lost the tripId).
- **iOS 7A committed** (2026-12-05, RoamReady iOS `a7ed339`): the same scope as Android 7A. Sign-in / sign-up and a session gate (Keychain tokens, single-flight refresh); the catalog from city packs only (hand-written gunzip + CryptoKit SHA-256); saved places and trips through an outbox of operations + a pull cursor (a 2 s debounced foreground scheduler: no WorkManager on iOS); SwiftData lightweight migration, then `LegacyDataQueue` queues v1's data once with ids LOWERCASED (v1 made uppercase UUIDs; the server stores lowercase); rename / delete / drag reorder (`movesFor` uses an LIS, so only the stops that moved get new keys). 65 tests (Swift Testing; the contract fixtures are Android's). Live check passed on the simulator: v1 trip + saves uploaded under lowercase ids, 8 packs installed then 304, rename / tick / drag APPLIED within ~2 s, an offline change waited ("Waiting to send 1") and went out on reconnect. Fixed during the check: "in 0 seconds" → "just now"; the demo Online switch hidden in the real app. See the app's docs/PHASE_7A_SUMMARY.md.
- **iOS 7B committed** (2026-12-05, RoamReady iOS `e3b3ffb`): the same scope as Android 7B, except push: no Firebase on iOS, so the trip reminder is a LOCAL notification at the server's moment (18:00 in the city, the evening before) and collaborators' changes show in each trip's Activity. Invites (ShareLink, `roamready://invite` + preview + join, roles, hand-over, remove, leave), dates/days/notes, the route on the phone (equal to `/route` to the metre), Optimize/Split as outbox operations, Open in Maps, Near me with an offline fallback, account settings. SwiftData lightweight migration + `storedFieldsVersion` so the next sync pulls everything once (the iOS twin of `MIGRATION_2_3`). 91 tests. Live check passed on the simulator: 12.7 km/159 min = server 12,700 m/159 min; optimize saved 3.7 km; split 4.5 km/57 min; a friend's viewer link joined, read-only, left (`removed_at` set); Near me 961 m online and offline; MI → 8.7 mi; a reminder's tap opened the trip. Fixed during the check: a crash on a notification tap (async delegate on a nonisolated method → completion handler off the main thread), Join not opening the trip (navigation during sheet dismissal), a stale activity feed. See the app's docs/PHASE_7B_SUMMARY.md.

---

## Why RoamReady, and What It Teaches

This is the 7th backend. The focus is still **backend expertise**. NoteMind (the AI project) waits for the AI track.

| Project | What it taught |
| --- | --- |
| SpendWise (sync) | Auth and refresh tokens; data owned by one user; money; SQL aggregation; a scheduler; production basics |
| Evently (async) | The event loop; races on shared rows; idempotency keys; outbox + worker; rate limits; SSE + LISTEN/NOTIFY |
| Momentum (async) | Offline two-way sync; calendars; analytics at scale; Redis, arq; ETag/If-Match; Docker; Prometheus |
| ConnectHub (async) | Per-viewer data; feeds (fan-out); hot counters; FCM push; Socket.IO chat; media uploads; moderation |
| DevJourney (async) | A CMS with versioned releases; catalog deltas; a learning graph (recursive CTEs); search ranking; tracing; partitioning |
| **RoamReady** (async) | **Places on a map, trips planned together, and a city that must work with no signal** |

What is new in this project:

1. **Geospatial data (PostGIS).** Every city and place gets real coordinates. We store them as `geography(Point)` with a GiST index, then answer questions no earlier project could: "places within 1 km of me", "the 10 nearest museums" (KNN with the `<->` operator), "which city am I in?", "how far is the next stop?". We compare `EXPLAIN` plans with and without the spatial index.
2. **Shared trips.** In every earlier project a row belonged to ONE user, or it was public. Here an itinerary can belong to **several people with different roles** (owner, editor, viewer). Every query must check membership. Two travellers can edit the same trip offline at the same time, and the server must merge their edits without losing any.
3. **Ordering that survives concurrent edits.** Today both apps store `position: Int`. If two people move stops at the same time, integer positions collide and every later stop has to be renumbered. We use **fractional indexing** (sort keys like `"a0"`, `"a0V"`, `"a1"`): inserting between two stops changes only ONE row, and two concurrent moves never clash.
4. **Route algorithms.** Distances between consecutive stops, the total walking distance, an **"Optimize route"** button (nearest-neighbour plus 2-opt, the classic travelling-salesman heuristics), and **"Split into days"**, which groups stops by proximity.
5. **Offline city packs behind a CDN.** A traveller downloads a city before the flight. The server builds one compressed, **content-addressed** file per city (`lisbon.<hash>.json.gz`) that never changes, so a CDN can cache it forever. A small **manifest** says which pack is current, so the apps re-download only the cities that changed. nginx plays the CDN in Phase 8.
6. **Third-party data ingestion.** We import places from **OpenStreetMap** (the Overpass API) with a **resilient HTTP client**: timeouts, retries with exponential backoff and jitter, `Retry-After`, a circuit breaker, and politeness limits. Imported places land in a **staging table**, get **de-duplicated** against existing places (similar name AND within 150 m), and wait in a **moderation queue** before they go live.
7. **Push for people, not just reminders.** "Sara invited you to *Lisbon weekend*", "Ali added 3 stops", and "Your trip starts tomorrow: your city pack is ready". Collaborator edits are **coalesced** (one push per 5 minutes, not one per tap).

---

## What the Apps Have Today (from their code, 2026-12-04)

Both apps are offline-first on fake data. **The UI reads only the local database. The network only fills that database.** That rule makes the integration easy: we swap the fake service for a real one, and the screens don't change.

| | Android | iOS |
| --- | --- | --- |
| Local store | Room v1 (exported schema) + DataStore | SwiftData (`MainActor` default isolation) |
| Networking | `TravelApiService` interface + `FakeTravelApiService` (450 ms delay); `INTERNET` permission already declared; no Retrofit yet | `TravelService` protocol + `FakeTravelService` reading bundled `cities.json` / `places.json` |
| Cities | 3: `lisbon`, `kyoto`, `cape-town` | 5: `paris`, `tokyo`, `newyork`, `rome`, `barcelona` |
| Places | 9 (ids like `belem-tower`) | 20 (ids like `paris-eiffel`) |
| Categories | LANDMARK, MUSEUM, FOOD, NATURE, SHOPPING, CULTURE | the same six, lowercase |
| Coordinates | **none** | **none** |
| Saved places | a separate table with a **snapshot** of the place | an `isSaved` flag on the cached place row (protected from cache clearing) |
| Itineraries | title + city; you can add only **saved** places; `position: Int`; visited flag; **no rename, delete or reorder** | title + city; stops have their OWN id; add, remove, visited, **reorder and delete** |
| Trip dates | none | none (listed as "future" in its roadmap) |
| Sync | "Sync all" re-downloads everything; a startup auto-sync if the cache is stale; a sync log in Room | the same; the sync log lives only in memory |
| Cache status | stale after 1× expiry, expired after 2× | stale after ½ expiry, expired after 1× (**different rule**) |
| Settings (device only) | dark mode, dynamic color, auto-sync, cache expiry, reset demo data | theme, auto-sync, cache expiry, reset demo data |
| Users | **none** | **none** |
| Tests | 57 (unit + Room + Compose) | 52 (Swift Testing) |

Fake-era shortcuts the backend must replace:
- **No users.** Saved places and trips live only on one phone and are lost on reinstall.
- **The two apps have different catalogs** (different cities and ids). This is the same situation as DevJourney.
- **"Sync all" downloads everything every time**, even if nothing changed. With 3 cities that's fine; with 300 it is not.
- **No coordinates**, so no "near me", no distances, no "open in Maps".
- **Integer positions** break as soon as two devices reorder the same trip.
- Android can't rename, delete or reorder a trip; iOS can. The server supports all of it, and Android gains those buttons in 7B.

**Git state:** both repos are clean on `main` and in sync with `origin` (only an untracked `.DS_Store` on Android). `feature/api-binding` can be created directly.

---

## Technical Decisions

- **One merged catalog: 8 cities, 29 places.** All of Android's and iOS's cities and places, with their EXISTING ids kept (`lisbon`, `belem-tower`, `paris`, `paris-eiffel`...), so saved places and trips already on a phone keep matching. Both apps then show all 8 cities. I add real coordinates (and a time zone and a bounding area per city) to the content files. The README explains why the catalog is merged, as in DevJourney.
- **Content as code, again, but simpler than DevJourney.** `content/cities/*.yaml` is the bootstrap. Phase 6 adds a small admin API (direct edits with `If-Match` and an audit log). There is no draft/review/release workflow this time: DevJourney already taught it. Here the "release" unit is a **city pack version**.
- **Categories:** UPPERCASE on the wire (Android's format). iOS already lowercases what it parses, so it needs no change.
- **Ids:** catalog ids stay readable slugs. User rows (itineraries, stops) use **client UUIDs**, so a trip created offline keeps its id after it syncs. iOS already gives stops their own id. Android gets one in 7A.
- **Dates:** ISO-8601 UTC on the wire. Trip dates are plain calendar dates (`2026-12-20`) in the CITY's time zone, because "Day 1 in Tokyo" means Tokyo's day, not the phone's.
- **Saved places keep a snapshot** (Android's design). If an editor retires or renames a place, your saved copy still shows it, marked "no longer listed".
- **Offline writes: an outbox plus a change feed.**
  - **Up:** the apps queue changes and send them as ONE batch of idempotent operations (`POST /me/sync/push`).
  - **Down:** `GET /me/sync/pull?cursor=` returns everything that changed for this user since the cursor, INCLUDING other members' edits to shared trips. A trip you were removed from comes back as a removal.
  - **Conflicts are field-level, last write wins, in server order.** A title edit and a visited tick by two people both survive. Reorders never conflict, thanks to fractional keys. A deleted trip stays deleted.
  - This is different from Momentum (one user, many devices) because here the "other writer" is another PERSON.
- **Permissions in one place.** A single `TripAccess` check (member? which role?) is used by every itinerary route, and a test sweep tries every route as a non-member, a viewer and an editor.
- **Push:** a NEW Firebase project for RoamReady (Android `co.bitfuse.roamready`), behind `PUSH_PROVIDER=log` until the files arrive, the same pattern as DevJourney. iOS has no Firebase, so iOS gets local notifications (the trip-start reminder) plus in-app activity.
- **External data:** OpenStreetMap through the Overpass API, at most one request at a time, with a generic User-Agent (no personal details) and ODbL attribution on imported places. Tests NEVER call the network: they replay recorded responses (`respx`).

---

## Data Model (first sketch)

**Catalog (shared):**
- `cities` (id slug, name, country, description, image_url, travel_tips TEXT[], time_zone, **center geography(Point)**, **bounds geography(Polygon)**, pack_version, status, updated_at)
- `places` (id slug, city_id, name, description, category, image_url, rating, **location geography(Point)**, address, source MANUAL/OSM, source_ref, attribution, status ACTIVE/RETIRED, updated_at)
  - GiST index on `location`, trigram index on `name`

**Accounts:** `users` (role TRAVELLER/EDITOR/ADMIN), `refresh_tokens`, `user_settings` (time_zone, distance_unit KM/MI, trip_reminders, collaborator_alerts), `devices` (installation id, platform, push token)

**Personal and shared:**
- `saved_places` (user_id, place_id, snapshot JSONB, saved_at, deleted_at)
- `itineraries` (id client UUID, owner_id, city_id, title, start_date, end_date, version, deleted_at, updated_at)
- `itinerary_members` (itinerary_id, user_id, role OWNER/EDITOR/VIEWER, joined_at, removed_at)
- `itinerary_stops` (id client UUID, itinerary_id, place_id, place snapshot, **sort_key TEXT (fractional index)**, day_index, visited, visited_at, note, added_by, deleted_at)
- `itinerary_invites` (token hash, itinerary_id, role, created_by, expires_at, max_uses, uses, revoked_at)
- `trip_activity` (itinerary_id, actor_id, kind, payload JSONB, created_at): "Ali marked Belém Tower visited"
- `change_log` (seq BIGSERIAL, entity_type, entity_id, itinerary_id NULL, user_id NULL, op): the change feed behind the sync cursor
- `applied_operations` (user_id, op_id): idempotency for the push batch

**Packs and ingestion:**
- `city_packs` (city_id, version, sha256, bytes, gzip_bytes, path, built_at)
- `import_runs` (source, city_id, started_at, finished_at, status, stats JSONB, error)
- `place_candidates` (run_id, source_ref, name, category, location, tags JSONB, status NEW/DUPLICATE/APPROVED/REJECTED, matched_place_id, reviewed_by)

---

## API (first sketch)

**Public catalog (cached, ETag/304, what the fake services return today):**
`GET /cities` · `GET /cities/{id}` · `GET /cities/{id}/places?category=`

**Geo and search (Phase 2):**
`GET /places/nearby?lat=&lng=&radius_m=&category=&limit=` · `GET /cities/locate?lat=&lng=` · `GET /search?q=&lat=&lng=`

**Auth and account:** `POST /auth/register|login|refresh|logout` · `GET|PATCH /me` · `GET|PATCH /me/settings` · `POST /me/devices` · `POST /me/deletion`

**My data (Phase 3):**
`PUT|DELETE /me/saved/{placeId}` · `GET /me/saved` · `PUT|PATCH|DELETE /me/itineraries/{id}` · `PUT|PATCH|DELETE /me/itineraries/{id}/stops/{stopId}` · `POST /me/sync/push` · `GET /me/sync/pull?cursor=`

**Sharing (Phase 4):**
`POST /me/itineraries/{id}/invites` · `POST /invites/{token}/accept` · `GET /me/itineraries/{id}/members` · `PATCH|DELETE /me/itineraries/{id}/members/{userId}` · `POST /me/itineraries/{id}/leave` · `GET /me/itineraries/{id}/activity`

**Trip planning (Phase 5):**
`GET /me/itineraries/{id}/route` · `POST /me/itineraries/{id}/optimize` · `POST /me/itineraries/{id}/split-days`

**Packs (Phase 6):** `GET /packs/manifest` · `GET /packs/{cityId}` (302 to an immutable `/static/packs/<city>.<hash>.json.gz`) · `/admin/cities/*`, `/admin/places/*`

**Ingestion (Phase 7):** `POST /admin/imports` · `GET /admin/imports/{id}` · `GET /admin/candidates?status=` · `POST /admin/candidates/{id}/approve|reject|merge`

---

## Phases

Each phase ends with tests, `docs/PHASE_N_SUMMARY.md`, README / LEARNING_NOTES / ROADMAP updates, and a **review stop**. Nothing is committed before your review.

### Backend

1. **Foundation, accounts and the geo catalog.**
   - Project setup, config, structured logging, error format (copied from DevJourney).
   - PostGIS enabled in the first migration.
   - Auth: register, login, refresh rotation, logout, rate limits; `/me`; settings.
   - The merged catalog: 8 cities and 29 places from YAML with coordinates, imported by `scripts/import_content.py`.
   - Public reads with the SAME shape as the apps' fake services, plus `latitude`/`longitude`, with ETag/304 and `Cache-Control`.
   - A seeded demo traveller.
2. **Geo queries and search.**
   - Nearby places (`ST_DWithin` + KNN `<->` order, distance in metres); "which city am I in?" (bounds, then the nearest city within 50 km).
   - Search across cities and places: trigram similarity for typos, plus a "near me" boost.
   - `EXPLAIN ANALYZE` with and without the GiST index on 1M generated places.
   - Hypothesis property tests (PostGIS distance vs a haversine formula).
3. **Personal data and offline sync.**
   - Saved places with snapshots.
   - Itineraries and stops with client UUIDs, rename, delete (tombstones), visited, and fractional-index reorder.
   - `POST /me/sync/push` (idempotent operations, each answered applied / rejected with a reason).
   - `GET /me/sync/pull` (a cursor over `change_log`).
   - The demo traveller gets a Lisbon trip.
4. **Shared trips, push and account deletion.**
   - Invites: a link token stored only as a hash, an expiry, max uses, revocation.
   - Roles and the `TripAccess` check everywhere; the pull feed now includes shared trips, member changes and removals; trip activity.
   - Concurrency tests: two editors offline, then both push.
   - Redis + arq worker; FCM push (invites, coalesced collaborator edits) behind `PUSH_PROVIDER=log`. **This phase asks you for the RoamReady Firebase files.**
   - `POST /me/deletion`: a shared trip passes to the longest-standing editor (or is deleted if there is none).
5. **Trip planning.**
   - Trip dates in the city's time zone and day grouping for stops.
   - `/route`: leg distances, total distance, an estimated walking time.
   - `/optimize`: nearest neighbour + 2-opt with a fixed start. It only PROPOSES an order; the app applies it as normal reorder operations, so it syncs and can be undone.
   - `/split-days`: proximity clusters balanced across the trip's days.
   - Trip-start reminder push ("your trip starts tomorrow"), at 18:00 in the city's time zone, the day before.
6. **Offline city packs and the admin catalog.**
   - The pack builder job: canonical JSON → sha256 → gzip → `var/packs/<city>.<hash>.json.gz`, rebuilt only when the city's content really changed.
   - The manifest (version, hash, sizes, ETag, short `max-age`).
   - Pack URLs with `Cache-Control: immutable`.
   - Admin edits to cities and places (`If-Match`, an audit log) trigger rebuilds.
   - We measure pack sizes (gzip vs raw) and "Sync all" in bytes: before vs after.
7. **Third-party ingestion (OpenStreetMap).**
   - A provider interface: `OverpassProvider` plus a fake.
   - The resilient httpx client (timeouts, retry with backoff + jitter, `Retry-After`, a circuit breaker, one request at a time).
   - Import runs as arq jobs, plus a weekly cron.
   - Staging candidates; de-duplication (pg_trgm name similarity AND `ST_DWithin` 150 m); approve / reject / merge.
   - Approving a candidate creates a place and rebuilds the city's pack.
   - Sabotage tests: a 429 storm, timeouts, a malformed response, and a crash in the middle of a run (it resumes without duplicates).
8. **Production.**
   - Docker Compose: the `postgis/postgis` image, API ×2, worker, Redis, and nginx as the **pack CDN** (immutable files served straight from disk, the manifest cached briefly).
   - OpenTelemetry (off by default).
   - Schemathesis over every operation.
   - A load test mixing catalog, nearby and sync traffic.
   - Measurements: nearby queries at 1M places; pack hit rate in nginx; a rolling restart with no dropped requests.

### Android integration (RoamReady Android, branch `feature/api-binding`)

The app's own roadmap ended at Phase 6, so the integration is **7A / 7B**.

- **7A: accounts, server catalog, packs and my data.**
  - Retrofit + kotlinx.serialization, sign-in and a session gate.
  - Room v2 (adds coordinates, server ids for stops, `sort_key`, an outbox) with a migration that KEEPS today's saved places and trips.
  - "Sync all" becomes manifest-driven pack downloads.
  - An outbox + pull sync with WorkManager (the constrained periodic work the app's docs already planned).
  - Itinerary rename / delete / reorder (Android doesn't have them today).
- **7B: shared trips, planning, nearby and push.**
  - An invite share sheet and accepting a link; members and activity.
  - Trip dates and days; route distances, "Optimize route", "Split into days"; "Open in Maps".
  - "Near me" in Places (location permission).
  - FCM (`google-services.json`).

### iOS integration (RoamReady iOS, branch `feature/api-binding`)

Also **7A / 7B**, the same scope as Android (Android is the spec). The differences:
- SwiftData's lightweight migration is done in place.
- Keychain tokens.
- Invites open through a `roamready://` link (no universal links, which need a real domain).
- No Firebase, so the trip-start reminder is a local notification and collaborator activity is shown in the app.
- Both apps also move to ONE cache-status rule, from the pack manifest ("update available"), instead of their two different timers.

---

## Decisions for the Plan Review

1. **RoamReady now, with the 8 backend phases above** (recommended), then Android 7A/7B, then iOS 7A/7B, as before.
2. **One merged catalog of 8 cities / 29 places, with the existing ids kept** (recommended). The alternative is per-platform catalogs.
3. **Shared trips (Phase 4) are in scope** (recommended). They are the main new backend lesson: multi-user authorization and concurrent offline edits. Without them, Phase 3 is close to a repeat of Momentum.
4. **Push:** a new Firebase project "RoamReady" for Android, asked for at the start of Phase 4 (recommended). The alternative is local notifications only, on both platforms.
5. **Real OpenStreetMap data in Phase 7**, called from your machine during development, with recorded responses in tests (recommended). The alternative is a fake provider only, which teaches the resilience patterns but never meets a real API's quirks.
6. **Trip dates, days and route optimisation (Phase 5) are in scope** (recommended). They add UI in 7B on both apps, but they are the most "real product" features of the plan.
7. **App phase names 7A / 7B** on both platforms (both apps' roadmaps end at Phase 6).
