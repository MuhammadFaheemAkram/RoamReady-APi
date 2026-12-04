# Phase 1 Summary: Foundation, Accounts and the Geo Catalog

## 🎯 Phase Goal

Stand up the async backend with **PostGIS**. Then give both apps **one shared catalog**:
- 8 cities and 29 places, with real coordinates and time zones;
- the same endpoints their fake services have today, so the apps' 7A phase only swaps the transport;
- per-city versions and HTTP caching, so refreshing costs almost nothing.

Accounts, devices and settings are ported from DevJourney, so that Phase 3 can attach saved places and trips to a user.

## 🧱 What Was Implemented

**Foundation (ported from DevJourney, trimmed):**
- config, the async engine, the error shape with `requestId`, the request-id middleware, logging, an injectable clock;
- JWT access tokens + rotating refresh tokens with reuse detection, Argon2 passwords, the `X-Installation-ID` header;
- devices + push tokens, the database-backed rate limiter, `/health` and `/ready`;
- the documented error responses in `/openapi.json`;
- the rules from DevJourney's fuzzing (dates must be ISO strings, never numbers; NUL characters are a 422).
- Removed for now: tracing, the worker, push sending, exports and deletion (each returns in the phase that needs it).

**PostGIS:**
- The first migration creates the `postgis` and `pg_trgm` extensions (`IF NOT EXISTS`). The README's setup creates them as superuser.
- `app/models/geo.py`: a small `Geography` column type, with no GeoAlchemy2 dependency.
  - `location` is a **STORED generated column** computed from `latitude`/`longitude`.
  - It has a GiST index, and is deferred with raiseload (Python never loads it).
- `alembic/env.py` skips PostGIS's own `spatial_ref_sys` table and can reflect `geography`, so `alembic check` is clean.

**Accounts:**
- `users` with `role` TRAVELLER / EDITOR / ADMIN (used from Phase 6).
- `user_settings`: `time_zone` + `distance_unit` (KM / MI).
- `GET/PATCH /me`, `GET/PATCH /settings`. A field that is sent replaces the value; a field left out keeps it; `null` is refused.

**The catalog:**
- `content/cities/*.yaml`: all of Android's and iOS's cities and places, with their ids, texts and images kept, plus coordinates and time zones.
- `app/domain/content.py` checks the files, collecting every problem with its file name:
  - shape, slugs, unique place ids, `https://`, IANA zones;
  - **a place within 50 km of its city**;
  - **two places at least 5 m apart**.
- `app/domain/geo.py`: haversine in plain Python, for the checks and as Phase 2's reference.
- Tables `cities`, `places`, `catalog_state` (one row).
- `scripts/import_content.py` (`--check`):
  - per-city content hash;
  - version + 1 only for cities that really changed;
  - retire instead of delete (a retired place comes back as ACTIVE);
  - one transaction under an advisory lock.
- Public reads: `/cities`, `/cities/{id}`, `/cities/{id}/places?category=`, `/places/{id}`.
  - A strong ETag per city version (and per filter); `If-None-Match` → 304; `Cache-Control: public, max-age=300`.
  - A retired or unknown city is a 404 even when a tag is sent.

**Seed:** `scripts/seed_demo_data.py` imports the catalog and creates `demo@roamready.app` (Asia/Karachi, km).

**Tests:** 86, against a real PostgreSQL + PostGIS test database:

| File | Tests |
| --- | --- |
| auth | 15 |
| devices | 13 |
| account | 8 |
| content | 21 |
| import | 11 |
| catalog API | 18 |

One sabotage check: without the advisory lock, the concurrent-import test fails with a duplicate key.

**Improvements I added beyond the plan:**
- **`GET /places/{id}`.** It isn't in the fake services, but a shared trip's stop or a deep link needs to fetch one place.
- **`placeCount` and `version` on cities.** "12 places" on a card without loading them, and the version Phase 6's packs use.
- **The 5 m duplicate-coordinates check,** which catches copy-pasted pins.
- **CHECK constraints in the database too:** latitude, longitude and rating ranges, `content_version >= 1`, and the single row of `catalog_state`. They hold even if someone writes SQL by hand.
- **No in-memory cache.** I measured instead: every answer is 1 or 2 queries, and a 304 is 1.

**Changed from the plan:**
- The `bounds` polygon per city moved to Phase 2, where "which city am I in?" uses it.
- `devices` stays from Phase 1 (as in DevJourney) so Phase 4 only adds sending.

## 🧠 Backend Concepts Demonstrated

1. **PostGIS:** an extension inside PostgreSQL (types, functions, the GiST index); no Python package needed.
2. **geography vs geometry:** metres on the ellipsoid vs degrees on a plane.
3. **SRID 4326 and longitude-first** `ST_MakePoint(x, y)`.
4. **Generated (computed) columns.** `GENERATED ALWAYS AS (...) STORED`: one source of truth, indexable. Only IMMUTABLE functions are allowed in it.
5. **A custom SQLAlchemy type** (`UserDefinedType`) and teaching Alembic's reflection a new type name.
6. **Deferred columns with raiseload:** don't load what Python never uses, and fail loudly if code tries to.
7. **Domain checks before the database:** a 50 km rule catches swapped coordinates.
8. **Per-entity versioning by content hash:** idempotent imports and fine-grained cache invalidation.
9. **Soft delete as a status** (ACTIVE/RETIRED) to keep references valid.
10. **Upsert** with `ON CONFLICT (id) DO UPDATE`, setting `updated_at` by hand (a Core statement skips ORM `onupdate`).
11. **Advisory locks** to serialize a job across processes.
12. **HTTP conditional requests:** strong ETags, weak comparison, `*`, 304 with validators, `public` vs `private, no-store`.
13. **Correlated subqueries** for counts (no N+1).
14. **Device vs account settings:** what follows the person and what stays on the phone.

## 🔄 Data Flow

**Import:**
1. `content/cities/*.yaml` → `load_content()`, the checks; on any problem: `ContentError`, with all problems listed.
2. `import_content(db, content)`:
   - take the advisory lock;
   - for each city: compare the hash, and upsert the city and its places with version + 1 (or skip it);
   - retire what's missing;
   - bump the `catalog_state` version;
   - COMMIT.

**Read:**
- `GET /cities/{id}/places` → `city_version()` (1 query).
  - **404** if the city is missing or retired.
  - **304** if the ETag matches.
  - Otherwise `list_places()` (1 query) → 200 + `ETag` + `Cache-Control`.

**Login:**
- `POST /auth/login` + `X-Installation-ID`:
  - rate limits;
  - Argon2 runs in a thread;
  - any older session on that installation is revoked;
  - access token + refresh token (a new family).

## 📁 Important Files

| File | What |
| --- | --- |
| `app/models/geo.py` | the `Geography` type and the lat/lng → point expression |
| `app/models/catalog.py` | `City`, `Place`, `CatalogState` |
| `app/domain/content.py` | the content rules (pure) |
| `app/domain/geo.py` | haversine |
| `app/services/catalog_import.py` | the import: hashes, versions, retiring, the lock |
| `app/services/catalog_service.py` | the reads, 1–2 queries each |
| `app/core/http_cache.py` | ETags, If-None-Match, 304 |
| `app/api/routes/catalog.py` | the four public endpoints |
| `alembic/versions/..._create_accounts_and_catalog.py` | extensions + all tables |
| `content/cities/*.yaml` | the catalog itself |

## 🧩 Important Classes

- **`Geography`:** a `UserDefinedType` that renders `geography(Point, 4326)` and accepts the reflected arguments.
- **`City` / `Place`:**
  - plain lat/lng, plus the computed `location`;
  - `status`;
  - `content_hash`/`content_version` on the city.
- **`CatalogState`:** the single-row catalog version.
- **`CityContent.content_hash()`:** canonical JSON (sorted keys, places sorted by id) → SHA-256.
- **`ImportResult`:** added / updated / retired cities, retired places, the catalog version.
- **`CatalogService`:** `catalog_version`, `list_cities`, `get_city`, `city_version`, `list_places`, `get_place`.

## 🎤 Interview Notes

- **"How would you store locations in PostgreSQL?"**
  - PostGIS `geography(Point, 4326)` with a GiST index.
  - I'd explain geography (metres, the ellipsoid) vs geometry (planar, degrees).
  - And the longitude-first order.
- **"Why a generated column?"**
  - The apps need plain numbers and the database needs a spatial type.
  - Generating one from the other makes them impossible to desync.
- **"How do you invalidate caches for a catalog?"**
  - Version per entity, used in the ETag.
  - The 304 check reads only the version.
  - Unrelated edits don't invalidate each other.
- **"Why not delete rows?"**
  - Other rows reference them: retiring keeps the history and the trips valid.
- **"Two servers run the import at once?"**
  - An advisory transaction lock serializes them.
  - The second one sees identical hashes and does nothing.
- **"Where should settings live?"**
  - Person-level ones on the server.
  - Device-level ones (theme, sync policy) on the device.

## ✅ Learning Checklist

- [ ] I can explain geography vs geometry and what SRID 4326 means.
- [ ] I know why `ST_MakePoint` takes longitude first, and how our checks catch a swap.
- [ ] I can read the generated column in the migration and say why only immutable functions are allowed.
- [ ] I can follow an import and say when a city's version goes up.
- [ ] I can explain why a 304 costs one query, and why a retired city is a 404 even with a tag.
- [ ] I know what the advisory lock protects, and what the sabotage check showed.
- [ ] I can say which of the apps' settings moved to the server and which stayed on the phone, and why.

## 🔮 Future Improvements

- **City bounds** (a polygon per city) for "which city am I in?" in Phase 2.
- **Images:** the catalog points at Unsplash/Picsum URLs. A real product would host and resize its own images (a CDN with width parameters) and add a placeholder colour.
- **A full download in one request:** the apps' "Sync all" will make 1 + 8 requests (about 13.6 KB in all). That's fine for 8 cities. Phase 6 replaces it with one pack per city.
- **Localization:** names and descriptions are English only. A `translations` JSONB or a table per language would come later.
- **Opening hours, prices and addresses** for places: they would come from OpenStreetMap in Phase 7.
