# Phase 3 Summary: Personal Data and Offline Sync

## 🎯 Phase Goal

Give each traveller **their own data on the server**: saved places and trips with ordered stops. It must keep working the way the apps already do, offline first:
- every action happens on the phone at once, online or not;
- later the phone **pushes** what it did and **pulls** what changed elsewhere;
- no edit is lost, nothing is applied twice, and two phones end up with the same data.

The two hard parts:
1. **Stop order** that survives concurrent edits (fractional indexing).
2. **A pull cursor** that never skips a change, even when transactions commit out of order.

## 🧱 What Was Implemented

**Tables** (migration `aa59b05e3ebf`):

| Table | Key | What |
| --- | --- | --- |
| `saved_places` | (user, place) | a snapshot of the place + `cityName`, `savedAt`; unsave = tombstone |
| `trips` | the phone's UUID | owner, city, title (1–80); delete = tombstone |
| `trip_stops` | the phone's UUID | a snapshot of the place, `sort_key` (COLLATE "C"), `visited`, `added_by`; remove = tombstone |
| `change_log` | BIGINT identity | `txid`, scope (user OR trip), entity, key: written by **triggers** |
| `sync_operations` | (user, opId) | every pushed operation's outcome + a hash of its body |

**The rules the database enforces:**
- a partial unique index: a place appears once per trip, among LIVE stops;
- a CHECK: exactly one scope per log row;
- the title length check.

**Triggers:** `roam_log_change()` on the 3 data tables.
- AFTER INSERT, and AFTER UPDATE `WHEN (OLD.* IS DISTINCT FROM NEW.*)`.
- So a no-change update logs nothing, and any write, even hand-written SQL, is logged.

**Fractional index** (`app/domain/fractional_index.py`, pure):
- `key_between(before, after)`, `keys_for(n)`, `is_valid_key`;
- base-62 digits in ASCII order; Greenspan's midpoint, plus an "increment" step for appends.

**`POST /me/sync/push`:**
- Up to 100 operations, applied in order: `SAVE_PLACE`, `UNSAVE_PLACE`, `CREATE_TRIP`, `RENAME_TRIP`, `DELETE_TRIP`, `ADD_STOP`, `MOVE_STOP`, `SET_STOP_VISITED`, `REMOVE_STOP`.
- A Pydantic **discriminated union** on `type`: a malformed operation is a 422 for the whole push.
- Each operation:
  1. **claims its opId** (`INSERT ... ON CONFLICT DO NOTHING`); a repeat gets the stored answer;
  2. runs in a **SAVEPOINT**;
  3. ends **APPLIED** or **REJECTED** with a reason code.
- Reason codes: `PLACE_NOT_FOUND`, `CITY_NOT_FOUND`, `TRIP_NOT_FOUND`, `STOP_NOT_FOUND`, `TRIP_ID_TAKEN`, `STOP_ID_TAKEN`, `PLACE_IN_OTHER_CITY`, `DUPLICATE_PLACE`, `TRIP_FULL` (100), `TOO_MANY_TRIPS` (200), `TOO_MANY_SAVED_PLACES` (1,000), `OP_ID_REUSED`, `CONFLICT`.
- "Already in that state" (unsave something not saved, remove twice, create the same trip again) is **APPLIED**.
- **Every stop operation locks its trip row first** (`SELECT ... FOR UPDATE`).
- **Deleting wins:** edits to a deleted trip or stop are rejected.
- **Rebalancing:** a sort key longer than 24 characters makes the server give the whole trip fresh short keys, in the same order.
- One transaction (one `txid`) per push.

**`GET /me/sync/pull?cursor=&limit=200`:**
- REPEATABLE READ, READ ONLY: one snapshot for the whole request.
- Log rows after the cursor **and below the snapshot's `xmin`**, ordered by `(txid, id)`. There are two scope queries (mine; my trips'), merged in Python.
- Each changed row comes once, as it is NOW, at its first position. A stop of a deleted trip reads as deleted.
- `cursor` = `"txid.id"`; `hasMore`.
- 422 for a malformed cursor; 409 `SYNC_RESET_REQUIRED` for a cursor beyond the server's newest transaction.

**REST reads:** `GET /me/saved-places`, `GET /me/trips` (with `stopCount` / `visitedCount` in one GROUP BY), `GET /me/trips/{id}` (stops in order).
- They are read-only: every write goes through the push.

**Seed:** the demo traveller gets 4 saved places and "Lisbon weekend" (Belém Tower visited, Time Out Market, Gulbenkian).
- It goes through the push, with uuid5 ids, so a re-run is a replay: 9 operations and 9 log rows, however many runs.

**Tests:** 227 (68 new):

| File | Tests |
| --- | --- |
| content / catalog / geo / search / auth / devices / account | 159 (unchanged) |
| **fractional index** | **16** (examples, 3 Hypothesis rules, PostgreSQL's order = Python's) |
| **push** | **30** (every operation and rejection, idempotency, triggers, rebalancing, 3 races) |
| **pull** | **17** (order, dedupe, tombstones, paging, query count, cursors, 2 commit-order races, two phones converging) |
| **trips API** | **5** |

**Sabotage checks:**
- **Without the trip lock:**
  - At first, the race test failed only 1 run in 4: the second request arrived ~20 ms late, after the first had committed.
  - An `asyncio.Barrier` now holds both pushes at the check-then-insert point. Without the lock, the two race tests fail **4 runs out of 4**; with it, they pass 4 out of 4.
- **Without `txid < xmin`:** the commit-order tests show a trip that is **never delivered** (1 of 2 trips reaches the phone).

**Measured:**
- **Sort keys:** 100 appends end at "zz8" (3 characters); 100 inserts squeezed into the same gap reach 21 characters. Hence rebalancing at 24.
- **Queries:** a full pull costs the same number of queries for 3 changes or 20 (one per kind of row).

**Improvements I added beyond the plan:**
- **Database triggers** write the change log, so no code path (including Phase 5's optimizer or an admin's SQL) can forget.
- **`OP_ID_REUSED`:** the same opId with a different body is refused, not answered with an unrelated old result.
- **Rebalancing,** so keys can't grow without bound.
- **The apps' own rules, enforced on the server:** a stop's place must be in the trip's city, and only once per trip (both apps do this in their UIs).
- **Limits:** 100 stops, 200 trips, 1,000 saved places, 100 operations per push.
- **`added_by_id` on stops,** ready for Phase 4's "Ali added 3 stops".
- **REST reads** for simple screens and debugging.

**Changed from the plan / notes for the apps (7A):**
- **Android's trip ids** are `"trip-<uuid>"`; the server wants the UUID. 7A drops the prefix.
- **Android's stops have no id** (the key is trip + place). 7A adds one (a Room migration) and a `sortKey` that replaces `position`.
- **No special first-sync mode:** a first pull reads the log from the start, tombstones included. A phone deleting a row it never had does nothing, and the apps need only one code path.

## 🧠 Backend Concepts Demonstrated

1. **Client-generated UUIDs** for offline-created rows (no temporary ids).
2. **Operation-based sync** vs state-based: per-field "last push wins", and why whole-object uploads lose edits.
3. **Idempotency by operation id** (claim with `ON CONFLICT DO NOTHING`, store the outcome, compare a payload hash).
4. **SAVEPOINTs** (`begin_nested`) for partial success inside one transaction.
5. **Lock the parent row** (`FOR UPDATE`) to serialize changes to an aggregate (a trip and its stops).
6. **Check-then-act races,** and how to TEST them deterministically (`asyncio.Barrier`).
7. **Fractional indexing:** keys between keys, append-friendly increments, rebalancing, and Hypothesis rules for it.
8. **Collations:** `COLLATE "C"` (byte order) vs language collations.
9. **Tombstones** and "delete wins".
10. **Partial unique indexes** (`WHERE deleted_at IS NULL`).
11. **Triggers** (`AFTER ... FOR EACH ROW`, `WHEN (OLD.* IS DISTINCT FROM NEW.*)`, `TG_TABLE_NAME`).
12. **Transaction ids and snapshots:**
    - `pg_current_xact_id()`, `pg_current_snapshot()`, `xmin` / `xmax`;
    - why sequence order ≠ commit order;
    - a cursor that is safe under concurrency.
13. **REPEATABLE READ** for a consistent multi-query read.
14. **Discriminated unions** in Pydantic.
15. **`count(*) FILTER (WHERE ...)`** for several counts in one pass.

## 🔄 Data Flow

**Push** (`POST /me/sync/push`, 3 operations):
1. Pydantic picks each operation's class by `type` (a bad one → 422, nothing applied).
2. For each operation:
   1. `INSERT INTO sync_operations ... ON CONFLICT DO NOTHING RETURNING op_id`. Nothing returned → seen before → return the stored outcome.
   2. `SAVEPOINT`, then apply:
      - stop operations: `SELECT trip FOR UPDATE`, then the checks, then INSERT/UPDATE;
      - the triggers add `change_log` rows (`txid` = this transaction);
      - flush.
   3. A rule says no → `ROLLBACK TO SAVEPOINT`, REJECTED + reason.
   4. `UPDATE sync_operations SET status, reason`.
3. COMMIT: every row and log entry of the push becomes visible at once.

**Pull** (`GET /me/sync/pull?cursor=611904.0`):
1. COMMIT the auth transaction, then `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY`.
2. `SELECT pg_snapshot_xmin(...), pg_snapshot_xmax(...)`. A cursor txid above `xmax` → 409.
3. My trip ids → log rows of my scope + my trips' scope with `(txid, id) > cursor AND txid < xmin`, `LIMIT limit + 1` each → merge and sort.
4. Distinct rows → 3 queries (saved places, trips, stops + their trip's `deleted_at`) → records or tombstones.
5. Cursor = the last row (`hasMore`) or `(xmin, 0)`. ROLLBACK (read-only).

## 📁 Important Files

| File | What |
| --- | --- |
| `app/domain/fractional_index.py` | sort keys: `key_between`, `keys_for` |
| `app/models/trip.py` | `SavedPlace`, `Trip`, `TripStop`, the snapshot mixin |
| `app/models/sync.py` | `ChangeLog`, `SyncOperation`, the trigger SQL, the cursor explanation |
| `app/schemas/sync.py` | the 9 operations (a discriminated union), results, records, the pull page |
| `app/services/sync_push.py` | applying operations: claims, savepoints, locks, rules, rebalancing |
| `app/services/sync_pull.py` | the snapshot, `xmin`, the cursor, dedupe, tombstones |
| `app/services/trip_service.py` | REST reads, row → record |
| `app/api/routes/sync.py`, `routes/trips.py` | the endpoints, and the app's sync loop in the docstring |
| `alembic/versions/..._saved_places_trips_stops_and_sync.py` | tables + triggers |
| `scripts/seed_demo_data.py` | the demo trip through the push |
| `tests/sync_helpers.py` | `op()`, `push()`, `pull_all()`, `apply_changes()` (a tiny "app") |

## 🧩 Important Classes

- **`SyncPushService`:** `push(operations)` → `_run_one` (claim → savepoint → record the outcome), one method per operation, `_lock_live_trip`, `_lock_live_stop`, `_rebalance_if_needed`.
- **`Rejected`:** a rule's refusal (`reason`, `message`) for one operation.
- **`SyncPullService`:** `pull(cursor, limit)`, `_log_rows(scope, ...)`, `_changes_for(page)`.
- **`Cursor`:** `(txid, log_id)`, ordered, `encode()` → `"txid.id"`.
- **`TripService`:** `list_saved_places`, `list_trips`, `get_trip`.
- **`PushRequest` / `Operation`:** the union of 9 operation classes, discriminated by `type`.
- **`Change`:** `{entity, id, deleted, record}`.

## 🎤 Interview Notes

- **"Design offline sync for a mobile app."**
  - The phone generates UUIDs and queues operations with ids.
  - Push them (idempotent, per-operation results), then pull changes since a cursor (idempotent upserts and tombstones).
  - Field-level last-writer-wins, and deletes win.
- **"Why not a sequence id as the sync cursor?"**
  - Sequences are handed out in start order, but rows become visible in commit order. A reader can see id 101 before 100 commits, and never come back for 100.
  - Fix: store the transaction id, only serve rows from transactions older than the snapshot's `xmin`, and order by `(txid, id)`. Or serialize writers through a counter row (Momentum), which doesn't fit data shared across users.
- **"How do you keep a user-ordered list consistent across devices?"**
  - Fractional indexing: one row changes per move; concurrent moves of different items never conflict.
  - Byte-order collation, and rebalancing when keys get long.
- **"How do you make a POST safe to retry?"**
  - A client-generated operation id, claimed atomically, with the outcome stored and a payload hash to catch reuse.
- **"How do you stop two requests both passing a 'max 100' check?"**
  - Lock the parent row (`FOR UPDATE`), or use a constraint.
  - And test it with a barrier, because timing-based race tests pass by luck.
- **"Why soft delete here?"** Other devices must learn about deletions; a row that vanished can't tell them.
- **"Triggers or application code for an audit/change log?"** Triggers can't be bypassed by another code path, and they share the transaction. The cost is logic hidden from the Python reader, so it's documented next to the models.

## ✅ Learning Checklist

- [ ] I can explain why both apps' `position: Int` breaks with two offline editors, and how sort keys fix it.
- [ ] I can compute `key_between("V", "W")` and `key_between("V", None)` by hand.
- [ ] I can say why the sort key column is `COLLATE "C"`.
- [ ] I can walk through a push: claim, savepoint, apply, record, commit.
- [ ] I know why a retried push applies nothing twice, and what `OP_ID_REUSED` catches.
- [ ] I can explain the trip lock, and why the race test needs a barrier.
- [ ] I can draw the commit-order race and explain `txid < xmin`.
- [ ] I can say what a pull returns for a stop whose trip was deleted, and why.
- [ ] I know which writes create change_log rows, and which don't (no-change updates).

## 🔮 Future Improvements

- **Purging:** tombstones, old `change_log` rows and `sync_operations` grow forever.
  - A nightly job with a "purge horizon"; cursors older than it get 409 (Momentum's Phase 7).
- **Conflict feedback:** tell the phone "your rename lost to a later one" (return the winning value with APPLIED-but-overridden).
- **A "sync now" nudge:** a silent push when someone else changes a shared trip (Phase 4).
- **Intent-based moves** ("after stop X") as an alternative to keys, if apps want the server to resolve gaps.
- **Client timestamps** (`savedAt` from the phone) for a truer "newest first" after a long offline period, with a sanity window against wrong clocks.
- **A push rate limit** per user, once the apps sync automatically.
