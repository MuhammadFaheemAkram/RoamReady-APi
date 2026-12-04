# RoamReady API: Learning Notes

Short notes per phase: the ideas worth remembering, in plain words. The phase summaries have the details.

---

## Phase 1: Foundation, Accounts and the Geo Catalog

### PostGIS is inside the database
`CREATE EXTENSION postgis` adds new column types, hundreds of `ST_` functions and a spatial index to PostgreSQL. Python needs no library for it: SQLAlchemy sends `func.ST_Distance(...)` like any other function. Installing an extension needs superuser rights, so on managed databases an admin does it once.

### geography vs geometry
- **geometry** is flat maths in the coordinates' own units. For lat/lng those are **degrees**, and a degree of longitude shrinks from 111 km at the equator to 0 at the poles.
- **geography** is maths on the real Earth (the WGS 84 ellipsoid), in **metres**.

A travel app asks "how many metres?", so it uses geography.

### SRID 4326, longitude first
- SRID 4326 = WGS 84, the system GPS uses.
- `ST_MakePoint(x, y)` takes x = longitude, y = latitude, the opposite of how people say it.
- A swap moves Lisbon into the ocean. Our content check (each place within 50 km of its city) and a test (`ST_X`/`ST_Y` read back) catch it.

### Generated columns
`location geography GENERATED ALWAYS AS (ST_SetSRID(ST_MakePoint(longitude, latitude), 4326)::geography) STORED`:
- PostgreSQL computes it on every insert and update.
- It can be indexed, and it can never disagree with the plain numbers.
- Only IMMUTABLE functions are allowed (same input → same output, always).

### The GiST index
- A B-tree orders values on one line, so it can't answer "near this point".
- **GiST** stores nested bounding boxes and can.

Phase 2 measures the difference with `EXPLAIN ANALYZE`.

### Versions per entity, ETags from versions
- Each city has `content_version`, bumped only when its content hash changes. The whole catalog has one version too.
- ETags are built from versions (`"places-lisbon-all-v3-f1"`), so the server can say 304 after reading ONE number.
- An edit in Rome leaves Lisbon's ETags valid.

### Retire, don't delete
Rows that other rows will point at (trips, saved places) get a `status`, never a DELETE. The catalog hides RETIRED rows; references stay valid.

### Content hash for idempotency
- Hash a **canonical** form (sorted keys, places sorted by id), not the raw file.
- Comments and indentation are then "no change", while a fixed typo is a change.
- Same hash → skip the city completely.

### Advisory locks
- `pg_advisory_xact_lock(7201)` is a mutex on a number, held until COMMIT.
- Two imports at once: one waits, then sees nothing to do.
- Without it, the race test fails with a duplicate primary key.

### Device settings vs account settings
- Follows you to a new phone → server (`timeZone`, `distanceUnit`).
- Describes this phone → stays local (theme, dynamic color, auto-sync, cache expiry).

### Measure before caching
- DevJourney kept its catalog JSON in memory because building it took 6 queries.
- Here every answer is 1–2 indexed queries over a few dozen rows, so a cache would only add staleness.
- HTTP caching (max-age, 304) already removes most repeat work.

---

## Phase 2: Geo Queries and Search

### ST_DWithin, not ST_Distance < r
- Both give the same rows.
- Only `ST_DWithin` can ask the GiST index for candidates first: 1 ms instead of 269 ms at a million places.
- Rule: put **index-aware predicates** in WHERE, and computed values in SELECT / ORDER BY.

### Radius vs KNN
- "Within 2 km, nearest first": `ST_DWithin` + `ORDER BY ST_Distance`. The index narrows, then a small sort.
- "The 10 nearest, however far": `ORDER BY location <-> point LIMIT 10`. The index walks outwards; there's no radius to guess.

### A geography box isn't a lat/lng rectangle
- In `geography`, a polygon's edges are **great circles** (the shortest path on the globe).
- Between two corners at 38.68° N, the edge bows north by ~3 m in the middle.
- Fine for "am I in Lisbon?", but a test that picks points exactly on the drawn edge will disagree. The property test keeps 100 m away from the edges.

### Trigrams
- `show_trgm('eifel')` = `{"  e"," ei","eif","el ","fel","ife"}`.
- **similarity** compares whole strings; **word_similarity** compares the query with the best-matching PART of the name. That's what a search box needs.
- `a <% b` is true when `word_similarity(a, b) >= pg_trgm.word_similarity_threshold`. This form can use a GIN trigram index; a WHERE on `word_similarity(...) >= 0.5` can't.
- **Calibrate the threshold on real data:** 0.5 here (the default is 0.6).

### IMMUTABLE vs STABLE
- An index stores computed values, so the function must give the same output for the same input **forever** (IMMUTABLE).
- `unaccent` is STABLE (its dictionary could change), so it can't be indexed directly.
- The recipe: an IMMUTABLE SQL wrapper that names the dictionary, here `roam_fold`. If the dictionary ever changes, REINDEX.

### set_config(..., true) and the pool
- Settings changed with `SET` live on the CONNECTION. With a pool, the next request on that connection would inherit them.
- `set_config(name, value, true)` (= `SET LOCAL`) lasts only until COMMIT or ROLLBACK. A test proves it.

### Route order
- FastAPI tries routes in the order they were added.
- `/cities/{city_id}` before `/cities/locate` means "locate" is a city id → 404.
- Register the specific routes first, and refuse the reserved words as ids.

### Adding a NOT NULL column to a full table
1. Add it as nullable.
2. Backfill.
3. `SET NOT NULL`.

If the real values come from somewhere else (the content files), the backfill must also make that source re-apply. Here it blanks the content hash, or the placeholder stays forever.

### Property-based tests
- State a rule, let Hypothesis generate the cases, and compare with an independent implementation (haversine vs PostGIS; brute force vs `ST_DWithin`).
- When a rule fails, Hypothesis **shrinks** the case to the simplest failure: `(0,0) → (0,1)`, one degree along the equator.

### Caching location-dependent answers
- `public` for the catalog: the same for everyone, so a CDN can share it.
- `private, max-age=60` for nearby, locate and search: they contain a position, so only the phone keeps them.

---

## Phase 3: Personal Data and Offline Sync

### The phone picks the id
A trip made offline needs an id before the server knows about it. A random UUID from the phone is final from the start: no "temp id → real id" step.

### Push operations, pull states
- **Push:** what the user DID ("rename trip X", "tick stop Y"). Each operation touches one field, so two phones' edits both survive.
- **Pull:** how things ARE now ("trip X is like this", "stop Y is gone"). Applying a state twice is harmless.

### Safe to retry
- Every operation has an `opId`, claimed with `INSERT ... ON CONFLICT DO NOTHING`.
- Claimed → apply it; already there → return the stored outcome.
- A hash of the body catches an opId reused for something else.

### Savepoints
- `async with db.begin_nested():` = SAVEPOINT. A failure rolls back to the bookmark, not the whole transaction.
- So operation 3 being refused doesn't undo operations 1 and 2, and the push still commits once.

### Lock the parent
- Check-then-insert ("fewer than 100 stops? then add") is a race between two requests.
- `SELECT trip ... FOR UPDATE` makes every change to one trip wait its turn.
- To TEST a race, force the overlap (an `asyncio.Barrier` at the risky point). Timing alone passed 3 runs in 4 even without the lock.

### Sort keys instead of positions
- Positions 0, 1, 2 force renumbering on every move.
- Keys like "V", "W", with "VV" between them, change ONE row per move.
- Byte order matters: `COLLATE "C"`, because a language collation sorts "a" before "B".
- Keys grow when squeezed into one gap (100 inserts → 21 characters), so the server rebalances past 24.

### Tombstones, and delete wins
- Removed rows get `deleted_at`, so other phones can hear "it's gone".
- An edit to something deleted is refused, and the phone drops it.

### Partial unique index
`UNIQUE (trip_id, place_id) WHERE deleted_at IS NULL`: once per trip among live stops, while a removed stop can be added again.

### Triggers write the change log
- `AFTER INSERT/UPDATE ... FOR EACH ROW`, plus `WHEN (OLD.* IS DISTINCT FROM NEW.*)` so a no-change UPDATE logs nothing.
- Any writer, even hand-written SQL, is logged, in the same transaction.

### Sequence order is not commit order
- Ids are handed out when a transaction WRITES, but rows appear when it COMMITS.
- A reader can see id 101 before 100 exists, and a "biggest id I've seen" cursor then skips 100 forever.

### The xmin cursor
- Store each row's transaction id (`pg_current_xact_id()`).
- `xmin` of the reader's snapshot = the oldest transaction still running; everything older is final.
- Serve rows with `txid < xmin`, ordered by `(txid, id)`, and use that pair as the cursor.
- A long transaction delays pulls, but never loses a change.

### REPEATABLE READ for a multi-query read
The pull's 5–7 queries all see one moment. `SET TRANSACTION` must be the transaction's first statement, hence the COMMIT before it.

---

## Phase 4: Shared Trips, Push and Account Deletion

### Authorization is a row, not a column
- Phase 3 asked `trip.owner_id == me`. Shared trips ask "which `trip_members` row do I have, and with which role?".
- Ask it in ONE function (`check_access`), and prove every route asks it with a sweep test (route × role).

### 404 for strangers, 403 for members
A stranger must not learn a trip exists (404, like a wrong id). A viewer can see it, so a refused edit says why: 403 `INSUFFICIENT_ROLE`.

### Lock first, then check
- "Is Omar a member?" read BEFORE the trip lock can be stale by the time Omar's stop is inserted.
- `SELECT trip FOR UPDATE`, then read the membership: removal and edit happen one after the other.
- To prove it, hold both requests at the dangerous point (a barrier): without the lock the test fails every run, not 1 in 3.

### Bearer tokens as hashes
- An invite link works for whoever holds it, like a password.
- Store `sha256(token)`, show the token once. A leaked table opens nothing.
- Fast hash is fine: 256 random bits can't be guessed. Passwords need Argon2 because humans pick guessable ones.
- Keep tokens out of URL paths: paths are logged.

### Two log scopes for one change
- `MEMBER` (trip scope): the member list, read by everyone in the trip.
- `TRIP_ACCESS` (user scope): "your access changed", read only by that person: the only row a REMOVED member still reads.

### Snapshot on join
A new member's cursor is already past the trip's history. The pull answers `TRIP_ACCESS` with the trip as it is now (trip, stops, members), trip first (the phone's foreign keys).

### Coalescing with job ids
- Every edit in a 5-minute window enqueues the SAME job id; arq keeps one.
- The job reads "activity after each member's bookmark", not its arguments: a duplicate finds nothing new, a lost one is caught up by the next.

### Advisory locks
`pg_advisory_xact_lock(hash)` locks a number, not a row: two copies of the push job wait for each other, editors don't wait for FCM.

### Unique index + hand-over = order matters
One live OWNER per trip (a partial unique index). Hand-over: demote, `flush()`, promote.

### Cascades meet triggers
- One `DELETE FROM users` ran two cascades together: delete my trips, SET NULL on stops I added elsewhere.
- SET NULL is an UPDATE, so the log trigger fired for a stop whose trip was being deleted: foreign key error.
- Fix: delete my trips first, then the user.

### autoflush=False surprises
Our sessions don't flush before queries. A query right after changing objects in Python sees the OLD rows: `flush()` first.

### New enum values in a migration
`ALTER TYPE ... ADD VALUE` can't be USED in the same transaction. Run it in `autocommit_block()`. Dropping a value means rebuilding the type.


## Phase 5: Trip Planning

### Dates vs instants
- "12 May" in Lisbon is a calendar DATE, not a point in time. Store a `DATE`; a UTC timestamp shows a different day on phones in other zones.
- The zone is only needed for "what's today?", and it's the CITY's zone (`ZoneInfo(city.time_zone)`), not the traveller's.
- Kotlin: `LocalDate` for the trip, `ZonedDateTime.now(ZoneId.of(...))` for today.

### Relative days
`day_index` (1, 2, 3) instead of a date per stop: moving the trip a week changes one row, and every stop keeps its day.

### Server-derived changes sync like any other
Shortening a trip clears `day_index` past the new end, in the same transaction. The change_log trigger logs those stops, so phones get them without any special code.

### Propose, don't apply
- `/optimize` and `/split-days` return push operations (minus `opId`).
- The app applies them through `/me/sync/push`: same checks, locks, history, notifications, offline outbox, and Undo.
- Read-only endpoints that need EDIT: a viewer couldn't apply the result, so say 403 up front.

### TSP, cut to size
- Visiting n stops in the shortest order is NP-hard (n! orders).
- Nearest neighbour: greedy, O(n²), ~20-25 % too long.
- 2-opt: reverse a segment when the two legs at its ends get shorter; repeat until nothing helps. Removes every crossing. Fixed start = never move position 0; open end = the last stop has no next leg.
- Run 2-opt on BOTH nearest neighbour and the user's own order, keep the shorter: never propose something worse than what they have.

### Route first, cluster second
One good route through everything, cut into balanced consecutive pieces. Consecutive stops on a short route are neighbours, so each piece is a neighbourhood, already in walking order.

### The fewest moves = the longest increasing subsequence
- Read the current sort keys in the PROPOSED order. The longest increasing run can keep its keys; everyone else gets a key in the gap between kept neighbours.
- Like DiffUtil computing moves instead of `notifyDataSetChanged()`.
- Many keys in one gap: bisect (middle first), so keys grow with log(n), not n.

### Testing heuristics
- You can't assert "optimal". Assert invariants: a permutation, the start first, never worse than the input, and no improving 2-opt move left.
- For small n, compare with brute force (7 stops = 720 orders).
- Add a timing bound when the code runs on the event loop.

### Cron that sends exactly once
- Don't schedule a job per trip (dates change, jobs go stale). Run every 15 minutes (half-hour zones exist) and ask "who is due now, in their city?".
- Narrow the scan with an indexed date range: tomorrow-somewhere is between UTC today and UTC today + 2.
- Claim with `INSERT ... ON CONFLICT DO NOTHING RETURNING`: two workers, one push. Key the claim by start date, so new dates remind again.
- Bookkeeping lives in its own table: a column on `trips` would fire the sync trigger and make every phone pull.

### Client timestamps
Offline-first apps know WHEN something happened ("ticked at 10:15"); the server only knows when it heard. Accept the client's time, but clamp it to now.

### Changing an idempotency hash safely
A new optional field changed `model_dump()`, so a pre-upgrade operation's retry would no longer match its stored hash (`OP_ID_REUSED`). Hashing with `exclude_none=True` keeps old operations' hashes identical.

## Phase 6: Offline City Packs and the Admin Catalog

### Content addressing
- Name a file after the hash of its content: `lisbon.3f9c0a1b2c3d4e5f.json.gz`. A new content is a new name, so an old name can never mean new bytes.
- That's what makes `Cache-Control: immutable` safe: a phone or CDN caches the file for a year and never asks again. Nothing to invalidate, ever.
- Kotlin: like Gradle's build cache keys, or a hashed asset name in a web build (`app.3f9c.js`).

### Same data, same bytes
- JSON: `sort_keys=True`, `separators=(",", ":")`, `ensure_ascii=False`, and the rows in a fixed order.
- gzip stores a modification time in its header: `gzip.compress(data, mtime=0)` makes the output reproducible.
- Nothing time-dependent inside the document (`builtAt` goes in the manifest).
- If any of this varied, every rebuild would look like a new pack and every phone would download again.

### Hash what the client keeps
The SHA-256 is of the JSON, not the gzip file. The phone gunzips, hashes, compares with the manifest, and only then saves: a check of exactly what it will store, whatever compression a future build uses.

### Idempotent builders need no lock
- Two builders of the same city read the same data and write the same bytes under the same name.
- Write to a temp file in the same folder, then `os.replace` (an atomic rename): readers see no file or the whole file.
- Insert the row with `ON CONFLICT DO NOTHING`. Running twice is wasted work, never a wrong result.
- Cleanup has to respect the order "file first, row second": a file nobody points at gets an hour before deletion.

### A consistent read
`SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY` as the transaction's first statement: the city and its places come from one snapshot, so an edit committing in between can't give a pack with a new city and old places.

### DISTINCT ON
`SELECT DISTINCT ON (city_id) ... ORDER BY city_id, version DESC`: the first row of each group, in one query. PostgreSQL only. In SQLAlchemy 2.1: `select(...).ext(distinct_on(...))`.

### Two caching speeds
- The manifest: short `max-age=60` + an ETag from its content. A repeat sync is one 304.
- The packs: a year, `immutable`. The short-lived thing points at the long-lived things.
- Same pattern as an HTML page (short) loading hashed JS bundles (forever).

### Optimistic concurrency with If-Match
- GET gives an `ETag` (a hash of the row's editable fields); PATCH must send it back in `If-Match`.
- No header: 428 Precondition Required (don't let clients skip the check). Stale: 412 Precondition Failed (reload, look, retry).
- No lock is held while an editor types for ten minutes; the check-and-write happens under a row lock in one transaction.
- Per-row ETags: an edit to Belém Tower doesn't block an editor working on Lisbon's description.

### One rulebook, two entry points
The admin API validates an edit with the SAME rules as the content files (`validate_city`): build the city as the files would describe it, then check it. A place 400 km from its city is rejected however it arrives.

### Audit in the same transaction, side effects after the commit
- The version bump, the catalog version and the audit row commit together: no edit without its history.
- The pack build is queued AFTER the commit: the worker must never read data that may still roll back. If Redis is down, the hourly cron catches up.

### Two sources of truth, made explicit
- The YAML files bootstrap the catalog; editors change it live. `edited_at` marks "the database knows better".
- The import skips such cities (and says so), `--force` overwrites them, and when the files match again (the fix was copied into the YAML) the city goes back to the files by itself.

### Measure honestly
- vs the apps today (everything again, every time): 13.3 KB → 0 bytes on a repeat sync.
- vs gzipped JSON + the ETags we already had: the bytes are close at 8 cities. The real wins are requests (9 → 1), one consistent file per city to store offline, and URLs a CDN can cache forever.
- Say which baseline you're comparing with.

## Phase 7: Importing Places from OpenStreetMap

### An interface in front of a third party
- `PlaceSource` is a `typing.Protocol`: anything with `async fetch(area) -> FetchResult` will do. `OverpassSource` calls the real API; `FakePlaceSource` answers from a dict.
- Kotlin: an interface with a Retrofit implementation and a fake for tests, injected by Hilt. Here the worker's `ctx` is the injection point.
- The rest of the code (parsing, staging, moderation) never knows where places came from.

### What makes an HTTP client resilient
- **Timeouts** on every call: connect 10 s, read = the query's own timeout + 30 s. A missing timeout is a worker stuck forever.
- **Retries** only for what can pass: 429, 500, 502, 503, 504, timeouts, dropped connections. A 400 is OUR mistake: retrying can't help.
- **Exponential backoff with full jitter:** wait `uniform(0, min(60, 2 × 2^(n-1)))`. Without jitter, every client that failed at the same moment retries at the same moment, again and again (a "thundering herd").
- **`Retry-After`** (seconds or an HTTP date) is a floor: never sooner than the server asked. Over 2 minutes: give up with `RetryLaterError` instead of blocking a worker.
- **Inject the clock, sleep and randomness:** the tests run a 429 storm in milliseconds and check every wait exactly. Kotlin: `TestDispatcher` + virtual time.

### The circuit breaker
- CLOSED: calls go through; consecutive failures are counted. 5 → OPEN.
- OPEN: calls fail at once (`CircuitOpenError`), no request at all, for 5 minutes.
- HALF_OPEN: ONE trial call. Success → CLOSED; failure → OPEN again.
- Why: retries help a blip; when the service is really down, they multiply the load on it and tie up every worker. The breaker fails fast and gives it room to recover.
- Per worker process (an object in memory), shared by all its jobs, with a lock: one request at a time, at least 1 s apart. Politeness to a free service is a requirement.

### Never hold a transaction across a network call
Claim the run (commit), fetch with no transaction open, then stage. A 45-second HTTP call inside a transaction holds a pooled connection and its locks for 45 s: with a pool of 10, ten slow imports stop the whole API.

### Leases and fencing tokens
- A run in RUNNING has a lease: `heartbeat_at`, renewed after every batch. Stale for 10 minutes → another worker may claim it (`UPDATE ... WHERE status = 'QUEUED' OR (status = 'RUNNING' AND heartbeat_at < now - 10 min) RETURNING`: atomic, so only one claim wins).
- The lease alone isn't enough: a worker paused for 11 minutes (a GC pause, a laptop lid) wakes up still believing it owns the run. `attempts` is a **fencing token**: each claim increments it, and every heartbeat and the final write say `WHERE attempts = <mine>`. The old worker's next write matches nothing, and it stops.
- The same idea as a version column for optimistic locking, applied to "who owns this job".

### Resumable work: batches + upserts
- Stage 50 candidates, renew the heartbeat, COMMIT. A crash loses at most one batch.
- `INSERT ... ON CONFLICT (osm_ref) DO UPDATE ... WHERE status IN ('NEW', 'DUPLICATE')`: running again updates what's there, never duplicates, and never touches a decided candidate.
- "Exactly once" is really "at least once + idempotent". The test kills a run after its first batch and checks that the resume ends with the same 13 candidates.

### Uniqueness the database enforces
- One open run per city: a PARTIAL unique index `(city_id) WHERE status IN ('QUEUED', 'RUNNING')`. Two simultaneous requests: one INSERT wins, the other gets an IntegrityError → 409.
- One place per OSM element: a partial unique index on `places.osm_ref WHERE osm_ref IS NOT NULL`.
- Check-then-insert in Python has a race; the index doesn't.

### Duplicates in one query: LATERAL
- For each new candidate, find the best catalog match: the same `osm_ref`, OR `GREATEST(similarity(fold(place), fold(name)), ... name:en ..., ... int_name ...) >= 0.5` AND `ST_DWithin(place, candidate, 150)`.
- `LEFT JOIN LATERAL (... ORDER BY ... LIMIT 1)` is "for each row, a correlated subquery that may return a row": like `candidates.map { c -> places.filter { ... }.maxBy { ... } }`, but in the database, on indexes.
- Both conditions: a name alone matches "Museu do Fado" in two cities; a distance alone matches every café beside a monument.
- Retired places count too: an import shouldn't bring back a place we removed on purpose.

### Staging and moderation
- Third-party data is a LEAD, not content: OSM has no descriptions, photos or ratings, and its tags are uneven. Candidates wait for an editor.
- Approve = the admin catalog's `create_place` with a `before_commit` hook that marks the candidate APPROVED in the same transaction. One write path: the same content rules, version bump, audit row and pack build as a hand edit.
- Merge links the element to an existing place and keeps our data. Reject keeps the row, so next week's import doesn't ask again.
- Lock order, always the same (the catalog advisory lock → the candidate → the city → the place): two moderators can't deadlock.

### Licences are requirements
OpenStreetMap data is under the ODbL: show "© OpenStreetMap contributors" wherever it's used. So `attribution` is a field on each place, in the API AND in the offline packs (a phone with no signal still shows it). Our hand-written places have none.

### Rolling deploys: old code is still running
- The live check found a real bug: an old worker (still on Phase 6 code) built format-1 packs after the new format was out, and the manifest served whichever pack was newest.
- Fix: the manifest only lists packs of the CURRENT format. Rule: during a deploy, new readers must survive data written by old writers.

### Testing a heuristic honestly
- A Hypothesis property said "2-opt is within 10 % of optimal". Hypothesis found a 14 % counterexample, then (after adding Or-opt) an 11 % one.
- Don't loosen the bound until it passes. Instead: be EXACT where it matters (≤ 8 stops, a normal day, ~1.5 ms) and test that with equality; above that, measure the heuristic statistically on a fixed seed (≥ 380 of 400 exact, worst < 10 %) and say so in the docs.

### Tests that never touch the network
- `respx` mocks httpx at the transport level: the real client code runs, the network doesn't.
- A REAL recorded Overpass answer (trimmed to 14 elements) in `tests/fixtures/`: the tests meet the real API's quirks (ways with a `center`, `name:en`, a hotel tagged as a castle) without calling it.

---

## Phase 8: Production

### The edge decides who the client is
- Behind a proxy, the API sees the proxy's address. The real one comes in `X-Forwarded-For`, and Uvicorn's `--proxy-headers` reads it.
- `$proxy_add_x_forwarded_for` APPENDS nginx's view to whatever the client sent. With "trust everything", Uvicorn takes the first entry, which is the client's own claim.
- So anyone could write their own IP address and get a new rate limit on every request. Found in the stack check: 429 never came.
- The edge must OVERWRITE: `proxy_set_header X-Forwarded-For $remote_addr`. A CDN in front of nginx would need `set_real_ip_from` with the CDN's ranges.
- Android analogy: never trust a value the client can set just because it arrived in a header.

### A CDN is just these rules
- Content-addressed files (`lisbon.<sha>.json.gz`): the bytes never change for a name, so `immutable` + a year. Served from disk with `sendfile`: Python never runs.
- The manifest: `max-age=60` from the API, revalidated with its ETag.
- `proxy_cache_lock`: one request per key goes to the origin; the rest wait for it.
- `proxy_cache_background_update` + `use_stale updating`: serve the expired copy while ONE request refreshes it.
- Measured: 100 % of pack, manifest and catalog requests answered by nginx alone. UPDATING / STALE in the log are those rules at work.
- Location-dependent answers (nearby, locate) are never cached. Their nginx location comes BEFORE the catalog regex, because regex locations match in order.

### Traces: where the time really goes
- The p95 jumped to 1.2 s about once a minute. The logs said nothing; the trace's slow span was `connect`, before any query.
- Cause: pool 10 + overflow 10. Overflow connections are CLOSED when they return, so each burst opened new PostgreSQL sessions: 83 in 30 s, each a process fork + a SCRAM password check, ~1 s when they piled up.
- Fix: pool 20, overflow 0. The same maximum, but they stay open. 0 new connections in a 20-s run; steady p95 ~20 ms.
- Overflow is for rare spikes, not for every burst. Count the connections: 2 replicas × 20 + worker 10 + scripts < 100 (`max_connections`).
- Don't trace query strings: nearby's `?lat=&lng=` is a person's location, and traces go to another system with other readers.

### The schema is the contract, so a wrong schema is a bug
- Pydantic applies the metadata in an `Annotated` in order. `Annotated[float, BeforeValidator(f), Field(ge=-90)]` made the JSON schema contain raw `"ge": -90` (which no client generator reads). A validator before `Field(pattern=...)` dropped the pattern entirely.
- Rule: `Annotated[type, Field(...), validator]`. The Field first, the validators last.
- A redirect documented as "200 JSON" is wrong too. A generated client would try to parse it.

### Lax parsing hides client bugs
- Pydantic's default ("lax") mode turns `0` into `false`, `0` into 1970-01-01, `"1764766800"` into a datetime, `false` into `0.0`.
- An app never MEANS any of those. If it sends them, it has a bug, and a 422 shows it on the first request instead of a wrong value in the database.
- `StrictBool`, plus small `BeforeValidator`s that refuse numbers for dates and booleans for numbers.
- BIGINT: Python's int has no limit, PostgreSQL's BIGINT does (2^63 − 1). Without `le=`, a huge id passed validation and asyncpg refused it: a 500. Now it's in TYPES (`RowId`, `PageBefore`), so a new route can't forget it. The routes added after Phase 1 had forgotten, 7 times.

### Zero-downtime restarts take two sides
- The app side: SIGTERM → stop accepting, finish in-flight requests (`--timeout-graceful-shutdown`), and Docker's `stop_grace_period` longer than that.
- The proxy side: a failed connect marks a server down for `fail_timeout` and retries the request on another (`proxy_next_upstream error timeout`; a POST only if it never reached the API).
- The first run dropped 753 requests: Docker said replica 1 was healthy after 6 s, but nginx still had it marked down (the default `fail_timeout` is 10 s). Restarting replica 2 then left nginx with NO live upstream.
- Fix: `fail_timeout=3s`, and a deploy that waits until the PROXY trusts the replica, not just Docker. Rerun: 0 dropped.
- Lesson: "healthy" depends on who you ask. A deploy must wait for the component that routes the traffic.

### Fuzzing finds what you didn't think of
- 474 tests passed, and Schemathesis still found 32 failures on the first run, 7 of them 500s.
- Some findings are the API being right (a 412 without `If-Match`, a push to a trip that doesn't exist): those go into a reviewed baseline file. Everything else is a bug.
- Every real finding became a regular test (`tests/test_fuzz_findings.py`), so it can't come back.

### Containers on an Apple Silicon Mac
- `postgis/postgis` publishes amd64 only. Under emulation it runs, slowly; `imresamu/postgis` is the same build, multi-arch.
- `nginx -t` checks the DEFAULT config path. With a custom `-c`, test and reload with the same `-c`.
- Mount a config DIRECTORY, not a single file: an editor that saves by replacing the file leaves a single-file mount on the old one.
- The VM costs about 2× on a full scan (452 ms vs 251 ms at 1M places), but with the index it's ~2 ms either way. The index matters far more than the machine.
