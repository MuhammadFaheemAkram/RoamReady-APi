# Phase 7 Summary: Importing Places from OpenStreetMap

## 🎯 Phase Goal

Until now, every place in RoamReady was typed by hand into a YAML file. That doesn't scale past a few cities. OpenStreetMap knows every museum, park and monument on Earth, for free. This phase brings those places in **without letting a third party write straight into our guide**, and **without falling over when that third party misbehaves**.

- **A provider interface:** the jobs ask a `PlaceSource` for a city's places. Overpass (the OpenStreetMap query API) is one implementation; a fake is another.
- **A resilient HTTP client:** timeouts, retries with backoff and jitter, `Retry-After`, a circuit breaker, one polite request at a time.
- **Import runs as worker jobs:** an admin asks for "Lisbon", the worker fetches, parses and **stages** candidates. A weekly cron does every city. A crash half-way resumes without duplicates.
- **Duplicates found automatically:** a candidate that's already in our catalog (the same element, or a similar name close by) is flagged.
- **A moderation queue:** editors approve (a new place, credited to OpenStreetMap), reject, or merge into an existing place. Approving rebuilds the city's pack.
- **Sabotage tests:** a 429 storm, timeouts, nonsense answers, a crash mid-run. No test touches the network.

Three questions make this phase interesting:
- **What do you do when someone else's server is slow, rate-limits you, or is down?** Retry the right failures, the right way, a limited number of times, and stop hammering a service that's really down.
- **How do you make a long job safe to kill at any moment?** Small committed batches, an upsert, a lease with a fencing token.
- **How much do you trust third-party data?** Enough to suggest; not enough to publish. A person decides.

## 🧱 What Was Implemented

**Tables and columns** (migration `3a1a0e77dd06`):

| Table | What | Notes |
| --- | --- | --- |
| `import_runs` | `id`, `city_id`, `source` (OSM), `status` (QUEUED, RUNNING, SUCCEEDED, FAILED), `requested_by` (null: the cron), `attempts`, `created_at`, `started_at`, `heartbeat_at`, `finished_at`, `stats` JSONB, `error` | **partial unique index** `(city_id) WHERE status IN (QUEUED, RUNNING)`: one open run per city |
| `place_candidates` | `osm_ref` (unique, `way/24341353`), `city_id`, `run_id`, `name`, `category`, lat/lng + a computed `geography` point, `tags` JSONB, `status` (NEW, DUPLICATE, APPROVED, REJECTED, MERGED), `matched_place_id`, `similarity`, `distance_m`, `reviewed_by`, `reviewed_at`, `review_note` | index `(city_id, status, id)` for the queue |
| `places` | `source` (MANUAL, OSM), `osm_ref` | partial unique index on `osm_ref`, a check on its format (`node|way|relation/<digits>`) |

The content files accept the same two optional fields (`source`, `osmRef`). The content hash leaves out empty fields, so no existing city got a new version from the change.

**The pure OpenStreetMap part** (`app/domain/osm.py`, no DB, no HTTP):
- `build_query`: Overpass QL for a city's box. Five selectors (museums and attractions, historic sites, parks, markets and theatres, malls), each requiring a `name` **and a `wikidata` tag** (notable sights, not every bench), `out center tags 1000`.
- `parse_element` → `(RawPlace, None)` or `(None, reason)`: `malformed`, `no_name`, `no_position`, `not_a_sight`. Ways and relations use their `center`.
- `display_name`: `name:en` > `int_name` > `name`, 2–120 characters, whitespace tidied.
- `category_for`: ordered rules, first wins: a museum in a castle is a MUSEUM; a hotel in a palace is skipped; a pastry shop tagged "attraction" is FOOD.
- `collapse_duplicates`: OSM often has a node AND a building for one museum. Same folded name within 150 m → keep the more notable one. Deterministic, whatever the input order.
- `most_notable`: rank by notability (Wikipedia, website, opening hours…) and keep the top 150.
- `suggest_place_id`: `tower-of-belem`, then `lisbon-tower-of-belem`, `-2`, `-3`… avoiding taken and reserved ids.

**The resilient client** (`app/core/resilient_http.py`):

| Piece | What |
| --- | --- |
| `RetryPolicy` | 4 attempts; backoff base 2 s, ceiling 60 s; `Retry-After` over 120 s → give up |
| `backoff_delay` | full jitter: `uniform(0, min(60, 2 × 2^(n-1)))`, never less than `Retry-After` |
| `parse_retry_after` | seconds or an HTTP date; garbage → none |
| `CircuitBreaker` | CLOSED → 5 consecutive failures → OPEN (fail fast, 300 s) → HALF_OPEN (one trial) → CLOSED or OPEN |
| `ClientGate` | per worker process: an `asyncio.Lock` (one request at a time), a 1 s minimum interval, the breaker |
| `ResilientClient.request` | retries 429 / 500 / 502 / 503 / 504, timeouts and dropped connections; a 400 is raised at once and doesn't count against the breaker |
| Errors | `UpstreamError(status_code)`, `RetryLaterError(retry_after_seconds)`, `CircuitOpenError` |

Clock, sleep, wall clock and randomness are all injected: the tests replay a 429 storm in milliseconds.

**The provider** (`app/integrations/overpass.py`):
- `PlaceSource`, a Protocol: `async fetch(CityArea) -> FetchResult(elements, stats)`.
- `OverpassSource`: POSTs the query, a generic User-Agent (no personal details), a read timeout of the query's own 90 s + 30. `parse_payload` rejects non-JSON, a missing `elements` list, and Overpass's "runtime error" remarks (it answers 200 with an error inside).
- `FakePlaceSource`: answers from a dict, can raise, records its calls. `OSM_PROVIDER=fake` uses it in the worker too.

**Import runs** (`app/services/ingestion.py`, `app/jobs/import_jobs.py`):
1. `request_import`: a QUEUED row (a second open run for the city → 409 `IMPORT_IN_PROGRESS`, decided by the index), then a job `import:<id>:a1`.
2. `claim_run`: `UPDATE … SET status RUNNING, attempts + 1, heartbeat_at = now WHERE id = … AND (QUEUED OR (RUNNING AND heartbeat_at < now − 10 min)) RETURNING`. Atomic: one claimer wins.
3. Commit, then fetch **with no transaction open**.
4. Parse, collapse, keep the top 150.
5. Stage in batches of 50: `INSERT … ON CONFLICT (osm_ref) DO UPDATE … WHERE status IN (NEW, DUPLICATE)`, then the heartbeat (`WHERE attempts = <mine>`, the fencing token), then COMMIT.
6. `mark_duplicates`: one SQL statement with a `LEFT JOIN LATERAL` (below).
7. SUCCEEDED with `stats`: `fetched`, `skipped` (by reason), `collapsed`, `notLongListed`, `staged`, `new`, `duplicates`, `decided`, `requests`, `retries`.

A failed fetch makes the run FAILED with the reason; nothing was staged. Three worker entries: `run_place_import` (timeout 900 s), the `weekly_place_imports` cron (Monday 03:00, cities spaced 5 minutes apart) and the `resume_stale_imports` cron (every 10 minutes: runs whose lease went stale get a new job `import:<id>:a<n>`).

**The duplicate check:** for each open candidate of the run, the best catalog place (retired ones too) where either
- `places.osm_ref = candidate.osm_ref` (similarity 1.0), or
- `GREATEST(similarity(roam_fold(place.name), roam_fold(name)), … tags.name …, … tags.int_name …) >= 0.5` AND `ST_DWithin(place.location, candidate.location, 150)`.

**Moderation** (`app/services/moderation.py`, `app/api/routes/admin_ingestion.py`):

| Method | Path | What |
| --- | --- | --- |
| POST | `/admin/imports` | **ADMIN**: 202, a QUEUED run |
| GET | `/admin/imports`, `/admin/imports/{id}` | runs, newest first, with stats and error |
| GET | `/admin/candidates`, `/admin/candidates/{id}` | the queue: `?cityId=&status=&before=&limit=`, keyset pages; `osmUrl`, `tags`, `match` |
| POST | `/admin/candidates/{id}/approve` | `{description, imageUrl, rating}` + optional `id`, `name`, `category`, `ignoreDuplicate`, `note` |
| POST | `/admin/candidates/{id}/reject` | `{note?}` |
| POST | `/admin/candidates/{id}/merge` | `{placeId?, note?}` |

- **Approve** calls the admin catalog's `create_place(..., osm_ref=…, before_commit=…)`: the content rules, a city version, an audit row, a pack build, and the candidate marked APPROVED **in the same transaction**. A DUPLICATE needs `ignoreDuplicate` (409 `CANDIDATE_IS_DUPLICATE` otherwise).
- **Merge** sets the existing place's `osm_ref` (still `source: MANUAL`: our text, no OSM credit). 422 `MERGE_TARGET_REQUIRED` with no match and no `placeId`; 409 `PLACE_ALREADY_LINKED`.
- Each candidate is decided once: 409 `CANDIDATE_ALREADY_REVIEWED`, even for two clicks at the same moment.
- Starting an import is ADMIN only; reviewing is EDITOR. The seed adds `admin@roamready.app`.

**Attribution (ODbL):** `PlaceResponse.attribution` is `"© OpenStreetMap contributors"` for `source: OSM` places and `null` for ours, in every place response and inside the packs. That changed the pack document, so `PACK_FORMAT` is now **2** and every pack was rebuilt.

**Two fixes found along the way:**
- **The manifest served old-format packs.** In the live check, a worker still running Phase 6 code picked up a `refresh_packs` job from the shared queue and built format-1 packs after the format-2 ones; the manifest showed whichever was newest. `latest_packs_statement` now only considers `format == PACK_FORMAT`. Regression test: `test_an_old_worker_cant_put_an_old_format_in_the_manifest`.
- **The Phase 5 optimizer.** A Hypothesis run found a trip where nearest neighbour + 2-opt was 14 % longer than the best order (the property allowed 10 %). Adding Or-opt (moving runs of 1–3 stops) brought it to 11 %. Instead of loosening the bound: `optimize_order` is now **exact up to 8 stops** (`best_order_exact`, ~1.5 ms for 8, a normal day), and `heuristic_order` (nearest neighbour + 2-opt + Or-opt) above. The tests check exact equality for small trips, and the heuristic statistically: on 400 seeded trips at least 380 must be exact and none more than 10 % off (measured: 397, worst 2.7 %). 100 stops: ~37 ms.

**Tests:** 474 (78 new):
- `test_osm_domain.py` (30): the recorded answer, tags kept, every skip reason, category rules, names, collapsing (order-independent), ids, the query;
- `test_resilient_http.py` (13): the sabotage cases below, plus backoff properties (Hypothesis) and `Retry-After` parsing;
- `test_ingestion.py` (20): starting runs, one open run per city (even at the same moment), staging, re-import, decisions preserved, the end-to-end Overpass path through respx, the storms, nonsense, a crash, a lost lease, two workers, a lost enqueue, the weekly cron;
- `test_moderation.py` (12): the queue, approve / reject / merge and their errors, the pack credit, the content rules, the files taking an approved place back;
- `test_packs.py` and `test_route_planning.py`: the two fixes.

| Sabotage | What the test checks |
| --- | --- |
| A 429 storm (3 × `Retry-After: 30`) | waits 30, 30, 30 s (the server's wish beats the 2/4/8 s backoff), then succeeds; `stats.retries` 3 |
| A storm that never ends | 4 attempts, 3 waits, then `UpstreamError`; the run is FAILED, nothing staged |
| `Retry-After: 3600` | no waiting at all: `RetryLaterError` after 1 request |
| Timeouts and a refused connection | retried; each wait random but under its ceiling (2, 4, 8 s), all different |
| A 400 | raised at once, no retry, the breaker untouched |
| A 504 outage | the circuit opens after 5 failures; the next job fails with no request; after the cooldown one trial decides |
| HTML instead of JSON, no `elements`, an Overpass runtime error | the run is FAILED at once with the reason |
| Malformed elements in a good answer | skipped and counted (`skipped.malformed`), the run succeeds |
| The worker killed after the first batch | the batch is durable; the lease blocks a takeover for 10 minutes; then the resume cron re-queues it; the second attempt ends with 13 candidates, not 18 |
| A slow worker that lost its lease | its next heartbeat raises `LeaseLostError`; it never writes again |
| Four jobs on one gate | never two requests in flight |

## 🧠 Backend Concepts Demonstrated

- **Ports and adapters.** A Protocol in front of a third party; a real adapter and a fake.
- **Resilience patterns.** Timeouts, retry only what can pass, exponential backoff with full jitter, `Retry-After` as a floor, giving up instead of sleeping an hour, a circuit breaker, client-side rate limiting.
- **Deterministic tests of time.** Injected clock, sleep and randomness; respx at the transport level; a recorded real answer as a fixture.
- **No transaction across a network call.** Claim, commit, fetch, then write.
- **Leases and fencing tokens.** A heartbeat for liveness; `attempts` so a zombie worker can't write.
- **At-least-once + idempotent = effectively once.** Committed batches and an upsert that skips decided rows.
- **Constraints over checks.** Partial unique indexes for "one open run per city" and "one place per OSM element".
- **Fuzzy + spatial matching in SQL.** `pg_trgm` similarity over several names, `ST_DWithin`, `LEFT JOIN LATERAL … LIMIT 1`.
- **Staging and human moderation** for third-party data, through the same write path as every other edit.
- **Licence compliance as a data field** (ODbL attribution in the API and offline packs).
- **Rolling-deploy safety.** New readers must ignore what old writers produce.
- **Honest testing of heuristics.** Exact where cheap, statistical where not, and the numbers in the docs.

## 🔄 Data Flow

**An admin imports Lisbon:**
```
POST /admin/imports {cityId: "lisbon"}               (ADMIN)
  INSERT import_runs QUEUED   (the partial unique index: a second one -> 409)
  -> COMMIT -> enqueue run_place_import(run 7, job_id "import:7:a1")   -> 202 {id: 7, status: QUEUED}
worker: run_place_import(7)
  claim: UPDATE … RUNNING, attempts 1, heartbeat_at now … RETURNING -> COMMIT
  fetch (no transaction): ClientGate lock -> wait 1 s since the last call? -> POST Overpass
     429 Retry-After 30 -> sleep 30 -> 200 (547 elements)
  parse: 4 not_a_sight, 7 node/way pairs collapsed, 386 below the top 150
  stage 3 × 50: upsert -> heartbeat WHERE attempts = 1 -> COMMIT
  mark_duplicates (one UPDATE … FROM … LEFT JOIN LATERAL) -> 3 DUPLICATE
  -> SUCCEEDED {fetched 547, staged 150, new 147, duplicates 3, requests 2, retries 1}
GET /admin/imports/7                                  -> the stats
```

**An editor works the queue:**
```
GET /admin/candidates?cityId=lisbon&status=DUPLICATE
  -> Tower of Belém (way/24341353), match: belem-tower, similarity 0.8, 7 m
POST /admin/candidates/{id}/merge {}
  catalog advisory lock -> lock candidate -> lock city -> lock place
  -> belem-tower.osm_ref = way/24341353 (still MANUAL) -> audit PLACE_UPDATED
  -> candidate MERGED -> COMMIT -> enqueue build_pack('lisbon')
POST /admin/candidates/{id}/approve {description, imageUrl, rating}     (Coliseu dos Recreios)
  -> create_place(source OSM, osm_ref) -> the content rules -> version + 1 -> audit PLACE_CREATED
  -> before_commit: candidate APPROVED -> COMMIT -> enqueue build_pack('lisbon')
GET /places/coliseu-dos-recreios -> "attribution": "© OpenStreetMap contributors"
```

**The worker dies half-way:**
```
run 7: batch 1 committed, killed during batch 2      (RUNNING, attempts 1, heartbeat 10:00)
10:05 resume_stale_imports: lease fresh -> nothing
10:12 resume_stale_imports: heartbeat < now − 10 min -> enqueue "import:7:a2"
worker: claim -> attempts 2 -> fetch again -> upsert batch 1 (updated) + 2 + 3 -> SUCCEEDED
the old worker, if it was only paused: heartbeat WHERE attempts = 1 -> 0 rows -> LeaseLostError, stops
```

## 📁 Important Files

| File | What |
| --- | --- |
| `app/domain/osm.py` | the query, parsing, names, categories, collapsing, ranking, ids (pure) |
| `app/core/resilient_http.py` | `RetryPolicy`, backoff, `Retry-After`, `CircuitBreaker`, `ClientGate`, `ResilientClient` |
| `app/integrations/overpass.py` | `PlaceSource`, `OverpassSource`, `FakePlaceSource`, `parse_payload` |
| `app/services/ingestion.py` | request, claim, stage, duplicates, finish, stale runs |
| `app/services/moderation.py` | the queue, approve, reject, merge |
| `app/api/routes/admin_ingestion.py` | `/admin/imports`, `/admin/candidates` |
| `app/schemas/ingestion.py` | request and response shapes |
| `app/jobs/import_jobs.py`, `app/jobs/worker.py` | the import job, the weekly and resume crons, the gate in the worker's startup |
| `app/models/ingestion.py`, `app/models/enums.py` | `ImportRun`, `PlaceCandidate`, the three enums |
| `app/services/catalog_admin.py` | `create_place(osm_ref, before_commit)`, `source` / `osm_ref` |
| `app/services/pack_builder.py` | the current-format filter |
| `app/domain/route_planning.py` | `or_opt`, `best_order_exact`, `heuristic_order` |
| `tests/fixtures/overpass_lisbon.json`, `tests/osm_support.py` | the recorded answer, `FakeTime`, `import_city` |

## 🧩 Important Classes

| Class / function | Role |
| --- | --- |
| `PlaceSource` / `OverpassSource` / `FakePlaceSource` | the interface and its two implementations |
| `ResilientClient` | one HTTP call with retries, backoff, the gate and the breaker |
| `CircuitBreaker` | `before_call`, `record_success`, `record_failure`; CLOSED / OPEN / HALF_OPEN |
| `ClientGate` | one request at a time per worker, spaced out, with the shared breaker |
| `RawPlace` | one parsed OSM element: ref, name, category, position, tags, notability |
| `ImportRun`, `PlaceCandidate` | the two new tables |
| `claim_run`, `_heartbeat`, `_stage_batch` | the lease, the fencing token, the resumable batch |
| `MARK_DUPLICATES_SQL` | the LATERAL duplicate query |
| `execute_run` | the whole run, steps 1–6 |
| `ModerationService` | `list_candidates`, `approve`, `reject`, `merge` |

## 🎤 Interview Notes

- **"You call a third-party API from a background job. What can go wrong and what do you do?"** Slow → timeouts. Rate-limited → back off, honour `Retry-After`, but never sleep an hour in a worker. Briefly down → retry with exponential backoff and jitter. Really down → a circuit breaker so you stop hammering it and fail fast. Wrong answer (200 with garbage) → validate and fail loudly. And never hold a DB transaction while waiting.
- **"Why jitter?"** Without it, every client that failed together retries together, at 2, 4, 8 s, and knocks the service over again. Full jitter spreads them out.
- **"Which errors do you retry?"** 429, 5xx, timeouts, connection errors. Not 4xx: the request itself is wrong, and it says nothing about the service's health.
- **"A job may be killed at any moment. How do you make it safe?"** Small batches that commit, writes that are idempotent (an upsert on a natural key), and a lease so another worker can take over a dead job, with a fencing token so a paused one can't come back and write.
- **"How do you prevent two imports of the same city?"** A partial unique index on "open runs per city". The database decides, so there's no race between check and insert.
- **"How do you find duplicates between two place datasets?"** Name similarity (trigrams, over every name variant) AND distance, both required. One SQL statement with a LATERAL subquery, on GiST and trigram indexes.
- **"Would you publish OSM data automatically?"** No: no descriptions, no photos, uneven tags. Stage it, let an editor decide, and send approvals through the same validation and audit as hand edits. And credit it: the ODbL requires attribution.
- **"How did you test all this without calling Overpass?"** respx mocks httpx at the transport, a real recorded answer as a fixture, and an injected clock so a 30-second backoff takes no time.

## ✅ Learning Checklist

- [ ] I can list which failures to retry, which not, and why.
- [ ] I can compute the full-jitter wait for attempt 3, and say how `Retry-After` changes it.
- [ ] I can draw the circuit breaker's three states and what moves between them.
- [ ] I can explain why the HTTP call happens with no transaction open.
- [ ] I can explain a lease, a fencing token, and the bug each one prevents.
- [ ] I can say why the staging upsert skips decided candidates.
- [ ] I can read `MARK_DUPLICATES_SQL` and explain the LATERAL join.
- [ ] I know why approval goes through `CatalogAdminService.create_place`.
- [ ] I can explain where the ODbL attribution appears and why it's in the packs too.
- [ ] I can describe the rolling-deploy bug in the manifest and its fix.
- [ ] I can explain why the optimizer is exact up to 8 stops and how the heuristic is tested above that.

## 🔮 Future Improvements

- **Wikidata enrichment:** most candidates have a `wikidata` id; a second source could suggest a description and a Commons photo, so approving is a review, not a writing task.
- **Bulk moderation:** approve several candidates with one form; keyboard shortcuts in an admin UI.
- **Change detection:** when an approved place's OSM element moves or closes, flag it ("Coliseu closed since 2025?") instead of only importing new places.
- **A per-host breaker in Redis**, shared by every worker process, if there are ever many workers.
- **A self-hosted Overpass or a planet extract** for many cities: no fair-use limits, no network in the import path.
- **Metrics:** import duration, retries, breaker opens, queue size per city (Prometheus in Phase 8).

## 📝 A note on the dev database

During this phase a chained shell command hid a failed migration step (its output went through `| tail`), and `alembic downgrade -1` ran against the **dev** database, taking it back to Phase 5 (dropping `city_packs`, `catalog_audit` and `cities.edited_at`). The schema was upgraded back to head at once, the packs were rebuilt by the seed, and the content was re-imported. The dev audit rows from the Phase 6 live check are lost. Since then, chained commands use `set -o pipefail` and explicit checks. No test or production-like data was affected.
