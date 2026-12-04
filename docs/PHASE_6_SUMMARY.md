# Phase 6 Summary: Offline City Packs and the Admin Catalog

## 🎯 Phase Goal

A traveller should be able to download a city **before the flight** and use it with no signal. And the catalog should be **editable live** by the team, without a deploy, and without breaking either of those things.

- **Offline city packs:** one gzipped file per city, holding its details and every place, exactly as the API returns them. Phones download only the cities whose pack changed.
- **A manifest** tells a phone, in one small request, which packs are current. When nothing changed, the answer is a 304.
- **An admin API** for editors: change cities and places safely (no lost updates, the same rules as the content files, an audit log). Every change rebuilds that city's pack.
- **Measure it:** pack sizes, and what "Sync all" costs before vs after.

Three questions make this phase interesting:
- **How do you make a file cacheable forever?** Name it after its content. A new content is a new name.
- **How do two editors not overwrite each other?** Optimistic concurrency: `If-Match` with the ETag they read.
- **Who owns the catalog, the YAML files or the editors?** Both, with an explicit rule for who wins.

## 🧱 What Was Implemented

**Tables and a column** (migration `ae25eea2f55a`):

| Table | What | Notes |
| --- | --- | --- |
| `city_packs` | PK `(city_id, sha256)`; `version`, `format`, `file_name`, `place_count`, `raw_bytes`, `gzip_bytes`, `built_at` | one row per pack built; index `(city_id, version)` for "the newest pack of each city" |
| `catalog_audit` | `id`, `actor_id` (SET NULL when the account goes), `action`, `city_id`, `place_id`, `changes` JSONB, `city_version`, `created_at` | `audit_action` enum: CITY_UPDATED, PLACE_CREATED, PLACE_UPDATED, PLACE_RETIRED, PLACE_RESTORED |
| `cities` | `edited_at` | set by an admin edit: "the database has changes the files don't" |

**The pack itself** (`app/domain/packs.py`, pure):
- the document: `{"format": 1, "city": <GET /cities/{id}>, "places": <GET /cities/{id}/places>}`;
- canonical JSON (sorted keys, no spaces, UTF-8 as is) → SHA-256 of that JSON → gzip level 9 with `mtime=0`;
- the file name: `lisbon.<first 16 hex of the sha256>.json.gz`. Same data, same bytes, same name.

**The builder** (`app/services/pack_builder.py`):
- `build_city_pack`: one `REPEATABLE READ, READ ONLY` snapshot for the city and its places. If a pack exists for this content version and `PACK_FORMAT`, and its file is on disk, nothing to do. Otherwise: bytes → temp file → `os.replace` → a row with `ON CONFLICT DO NOTHING`. No lock: two builders write the same bytes.
- `build_all_packs`: every active city (the current ones are skipped quickly).
- `collect_old_packs`: rows (and files) replaced more than `pack_keep_days` (7) ago go; the newest pack of each city never does. A file with no row is deleted only after an hour (it may be a pack whose row is about to commit).

**Public routes** (`app/api/routes/packs.py`):

| Method | Path | What |
| --- | --- | --- |
| GET | `/api/v1/packs/manifest` | active cities' newest packs: `cityId`, `cityName`, `version`, `sha256`, `url`, `bytes`, `gzipBytes`, `placeCount`, `builtAt`. ETag from the content, 304, `max-age=60` |
| GET | `/api/v1/packs/{cityId}` | 302 to the current file (`max-age=60`); 503 `PACK_NOT_READY` + `Retry-After: 60` before the first build; 404 for unknown or retired cities |
| GET | `/static/packs/{file}` | the file, `application/gzip`, `public, max-age=31536000, immutable`. Only names matching the pack pattern are served |

**The admin catalog** (`app/api/routes/admin_catalog.py`, `app/services/catalog_admin.py`), role EDITOR or ADMIN:

| Method | Path | What |
| --- | --- | --- |
| GET | `/admin/cities` | all cities, retired too, with `version`, `editedAt`, `pack` |
| GET / PATCH | `/admin/cities/{id}` | ETag / `If-Match` |
| GET / POST | `/admin/cities/{id}/places` | all places, retired too / add one (201) |
| GET / PATCH | `/admin/places/{id}` | ETag / `If-Match`; `status` ACTIVE ↔ RETIRED |
| GET | `/admin/audit` | `?cityId=&before=&limit=` newest first, keyset paging (`nextBefore`) |

Every write:
1. takes the import's advisory lock (one catalog writer at a time) and locks the row;
2. checks `If-Match` (428 without it, 412 if stale; `*` and `W/` understood);
3. builds the city as the content files would describe it and runs the files' own rules (`validate_city`): 422 `CONTENT_RULES` with the list of problems;
4. if nothing really changed, returns the row as it is (no version, no audit, no build);
5. otherwise: new content hash, `content_version + 1`, `edited_at`, catalog version + 1, an audit row with only the changed fields `{from, to}`, COMMIT;
6. then queues `build_pack(city)` with the job id `pack:<city>:v<version>`.

Other errors: 409 `PLACE_ID_TAKEN` (retired ids too: an id is forever), 409 `LAST_PLACE` (a city keeps one active place), 409 `CITY_RETIRED`; a reserved id like `nearby` → 422.

**The import and the editors** (`app/services/catalog_import.py`, `scripts/import_content.py`):
- a city with `edited_at` is **skipped** (the script prints it), so a deploy never silently undoes an editor's fix;
- `--force` writes it from the file and clears `edited_at`;
- when an edited city matches its file exactly again (the fix was copied into the YAML, or reverted), the import clears `edited_at` by itself (`released_cities`), with no new version;
- after an import, the script builds the packs.

**The worker** (`app/jobs/pack_jobs.py`):
- `build_pack(city_id)`: queued by every admin edit;
- `refresh_packs`: a cron at minute 5 of every hour (and at startup) that builds anything missing (Redis was down, the worker was off) and removes old packs.

**Demo:** the seed builds every pack and creates `editor@roamready.app` ("Demo Editor", role EDITOR).

**Measured** (`scripts/measure_packs.py`, against the running API):

| | requests | bytes | if the JSON were gzipped |
| --- | --- | --- | --- |
| Packs, all 8 cities | | 13.5 KB raw | 5.9 KB gzip (43 %) |
| First sync, before (`/cities` + places per city) | 9 | 13.3 KB | 5.7 KB |
| First sync, after (manifest + 8 packs) | 9 | 7.9 KB | 6.6 KB |
| Repeat, nothing changed: the apps today | 9 | 13.3 KB | 5.7 KB |
| Repeat, nothing changed: with Phase 1 ETags | 9 (all 304) | 0 | 0 |
| Repeat, nothing changed: after | **1** (304) | 0 | 0 |
| Repeat, Lisbon changed: with ETags | 9 | 0.9 KB | 0.5 KB |
| Repeat, Lisbon changed: after | **2** | 2.7 KB | 1.4 KB |

The honest reading: against what the apps do today, packs win clearly. Against gzipped JSON plus the ETags we already had, the **bytes** are close at 8 cities (the manifest itself is ~2 KB). The real wins are **requests** (9 → 1, and it stays 1 with 300 cities, where ETags alone would make 301), **one consistent file per city** to store offline, and **URLs a CDN can cache forever**. Gzipping the manifest (nginx, Phase 8) closes most of the byte gap.

**Tests:** 396 (34 new):
- `test_packs.py` (17): canonical JSON, reproducible gzip, the file name; a pack equals the API's responses; not rebuilt when unchanged; a lost file is rebuilt; a content change gives a new pack and keeps the old file; retired cities; two builders at once; a new pack format; cleanup after the grace period; the manifest, the download's SHA-256 and headers, ETag/304, a retired city; the redirect; only pack names served; packs under 60 % of the JSON;
- `test_admin_catalog.py` (17): roles; 428 / 412 / success with version, audit and the queued job; two editors at once (one 200, one 412); per-row ETags; a no-op PATCH; nulls and unknown fields; the content rules (bounds, time zone, a place 400 km away); create (409, reserved id, outside the city, a duplicate spot); retire / restore; the last place; public ETags move only for the edited city; the audit log and paging; edit + undo gives the files' hash back; the import skips an edited city and `--force` overwrites; a fix copied into the file hands the city back; the `build_pack` and `refresh_packs` jobs.

## 🧠 Backend Concepts Demonstrated

- **Content addressing.** The file name contains the hash of the content, so an old URL can never mean new bytes. That makes `Cache-Control: immutable` safe.
- **Deterministic serialization.** Sorted keys, fixed separators, a fixed row order, and gzip with `mtime=0`: the same data gives the same bytes, so a rebuild changes nothing for the phones.
- **Integrity checks end to end.** The manifest's SHA-256 is of the JSON; the app verifies what it stores, after gunzip.
- **Idempotent work instead of locks.** Same inputs, same output, an atomic rename, `ON CONFLICT DO NOTHING`. Running twice is harmless.
- **Snapshot reads.** `REPEATABLE READ, READ ONLY` for a consistent multi-table read.
- **`DISTINCT ON`.** "The newest row per group" in one query.
- **Two caching speeds.** A short-lived manifest (60 s + ETag) points at files cached for a year.
- **Optimistic concurrency.** `ETag` + `If-Match`, 428 and 412. No lock held while a person edits.
- **One rulebook for every entry point.** The API runs the content files' validation.
- **Audit in the same transaction; side effects after the commit.** No change without history; no job reading uncommitted data; a cron as the safety net.
- **Two sources of truth with an explicit rule.** `edited_at`, skip, `--force`, and release when they match again.
- **Garbage collection with grace periods.** Keep replaced files for clients mid-download; don't delete a file whose row may be committing.
- **Measuring against the right baseline.** Requests vs bytes, raw vs gzip, today's apps vs the ETags we already had.

## 🔄 Data Flow

**An editor fixes Lisbon's description:**
```
GET  /admin/cities/lisbon                          -> 200, ETag "a-4873…"
PATCH /admin/cities/lisbon  If-Match: "a-4873…"   {description}
  advisory lock -> lock the city row -> ETag matches?
  -> build the city as a content file -> validate_city (the files' rules)
  -> changed? new content_hash, content_version 3 -> 4, edited_at, catalog version + 1
  -> catalog_audit (CITY_UPDATED, {description: {from, to}}) -> COMMIT
  -> enqueue build_pack('lisbon', job_id 'pack:lisbon:v4')       -> 200, ETag "a-9c1e…"
worker: build_pack('lisbon')
  snapshot read -> no pack for v4 -> JSON -> sha256 -> gzip -> temp file -> rename
  -> city_packs row -> "lisbon v4: 703 bytes"
```

**A phone taps "Sync all":**
```
GET /api/v1/packs/manifest  If-None-Match: "manifest-…old"
  -> 200 (Lisbon's sha256 changed), new ETag
for each entry: sha256 == the one I hold? skip : download
GET /static/packs/lisbon.a85db9b5e261f21b.json.gz   (immutable: CDN / HTTP cache may answer)
  gunzip -> sha256(JSON) == manifest's? -> save city + places in one Room / SwiftData transaction
Next sync, nothing changed: GET manifest -> 304. Done.
```

**A deploy after an editor's change:**
```
import_content: Lisbon's file hash != the database's, edited_at set -> SKIP, warn
  ... a developer copies the fix into lisbon.yaml ...
import_content: hashes equal, edited_at set -> clear edited_at ("back under the files' control")
import_content --force: write every city from its file, edited_at = NULL
```

## 📁 Important Files

| File | What |
| --- | --- |
| `app/domain/packs.py` | canonical JSON, SHA-256, reproducible gzip, the file name and its pattern |
| `app/services/pack_builder.py` | build one / all packs, the newest-per-city query, cleanup |
| `app/services/pack_service.py` | the manifest and its ETag, the current file of a city, cache headers |
| `app/api/routes/packs.py` | `/packs/manifest`, `/packs/{cityId}`, `/static/packs/{file}` |
| `app/services/catalog_admin.py` | admin reads and writes, ETags and `If-Match`, the content rules, audit, the queued build |
| `app/api/routes/admin_catalog.py` | the admin routes (EDITOR / ADMIN) |
| `app/schemas/admin.py`, `app/schemas/packs.py` | request and response shapes |
| `app/models/catalog_admin.py` | `CityPack`, `CatalogAudit` |
| `app/domain/content.py` | `validate_city`, shared by the files and the API |
| `app/services/catalog_import.py` | skip / force / release for edited cities |
| `app/jobs/pack_jobs.py`, `app/jobs/worker.py` | `build_pack`, the hourly `refresh_packs` cron |
| `scripts/measure_packs.py` | the before / after measurement |
| `tests/test_packs.py`, `tests/test_admin_catalog.py` | the tests |

## 🧩 Important Classes

| Class / function | Role |
| --- | --- |
| `PackBuild` | the result of one build: built or not, file name, version, sizes |
| `build_city_pack(db, city_id)` | the snapshot read, the "already current?" check, bytes → file → row |
| `collect_old_packs(db)` | removes replaced packs after `pack_keep_days`, and stray files after an hour |
| `latest_packs_statement()` | `DISTINCT ON (city_id)`: the newest pack of each city |
| `PackService` | `manifest()` (with its ETag) and `current_file(city_id)` |
| `CatalogAdminService` | admin reads, `update_city`, `create_place`, `update_place`, `audit` |
| `check_if_match(header, etag)` | 428 / 412 / pass |
| `CityPack`, `CatalogAudit` | the two new tables |
| `ImportResult.skipped_cities` / `released_cities` | what the import left to the editors, and what it took back |

## 🎤 Interview Notes

- **"How would you let users download content for offline use, and keep it fresh?"** One file per unit (a city), named by the hash of its content, served with `immutable`. A small manifest with an ETag lists the current hashes; the client downloads only the ones it doesn't have and verifies each hash before storing it.
- **"Why put the hash in the file name instead of using ETags on the file?"** An ETag still costs a request per file to revalidate. A content-addressed URL never needs revalidating: caches (the phone's, a CDN's) answer it forever, and a change is simply a new URL.
- **"Two workers build the same pack at the same time. What happens?"** Nothing bad: same data, same bytes, same name. Each writes a temp file and renames it (atomic); the row insert ignores the duplicate. Idempotence instead of a lock.
- **"How do you stop two admins overwriting each other?"** ETag on GET, `If-Match` on PATCH: 412 when someone else saved first, 428 when the header is missing. The check and the write happen under a row lock in one short transaction; nothing is locked while someone types.
- **"Where do you trigger the rebuild: before or after the commit?"** After. Before, the worker could read data that then rolls back. And a periodic job catches any trigger that got lost.
- **"Files in git and a live admin: who wins?"** Explicitly decided per city: an editor's change marks the city; the import skips it unless forced, and takes it back once the files match.
- **"Did it help?"** Measured: 43 % of the size gzipped; a repeat sync is 1 request instead of N+1. Against gzipped JSON with ETags, bytes are similar at this size; the win is requests, consistency and cacheability.

## ✅ Learning Checklist

- [ ] I can explain why the pack's file name contains its hash, and what `immutable` promises.
- [ ] I know what makes two builds byte-for-byte identical (and what `mtime=0` is for).
- [ ] I can say why the SHA-256 is of the JSON, not of the gzip file.
- [ ] I can explain why the builder needs no lock, and why cleanup needs a grace period.
- [ ] I can write a `DISTINCT ON` query for "the newest row per group".
- [ ] I can explain the two caching speeds (manifest vs packs).
- [ ] I can walk through 428 vs 412 and what the client does after each.
- [ ] I know why the build is queued after the commit, and what catches a lost job.
- [ ] I can explain skip / `--force` / release for cities an editor changed.
- [ ] I can read the measurement table and say what packs win, against which baseline.

## 🔮 Future Improvements

- **Gzip the manifest** (nginx in Phase 8) and, at hundreds of cities, a delta manifest (`?since=<catalog version>`) so the list doesn't grow with the catalog.
- **Binary diffs** between a city's pack versions (zstd dictionaries or bsdiff) for big cities that change a little.
- **Images in packs**, or a separate per-city image bundle, so places show their photos offline.
- **Signed packs** (an Ed25519 signature in the manifest) if packs are ever served from third-party mirrors.
- **Draft edits and preview** before publishing (DevJourney's release workflow), if the editing team grows.
- **Push "Lisbon updated"** to phones that downloaded Lisbon, instead of waiting for their next sync.
- **Admin UI:** a small web page on top of these endpoints, with the 412 shown as "someone else changed this: reload".
