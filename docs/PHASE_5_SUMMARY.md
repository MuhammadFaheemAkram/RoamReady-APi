# Phase 5 Summary: Trip Planning

## 🎯 Phase Goal

Turn a list of stops into a **plan**:
- a trip gets **dates**, and its stops get **days** ("day 2: Gulbenkian");
- the app can show the **route**: how far from stop to stop, and roughly how long to walk;
- the server can **propose a shorter order** (`/optimize`) and **spread the stops over the days** (`/split-days`), without taking the decision away from the traveller;
- everyone in the trip hears **"your trip starts tomorrow"** at 18:00 in the trip's city, the evening before.

Three questions make this phase interesting:
- **Whose clock?** A Lisbon trip's "12 May" is Lisbon's 12 May, whoever plans it from Karachi.
- **Who applies a proposal?** The server computes; the app applies, through the same sync push as any edit.
- **How do you solve an NP-hard problem in a request?** You don't: you use a good heuristic and say so.

## 🧱 What Was Implemented

**Columns and a table** (migration `0277aa63fb74`):

| Table | Added | Rules in the database |
| --- | --- | --- |
| `trips` | `start_date`, `end_date` (DATE) | both or neither; end ≥ start; at most 30 days; partial index on `start_date` for live dated trips |
| `trip_stops` | `day_index` (1–30, NULL = not scheduled), `note` (1–500 chars, NULL = none), `visited_at` | CHECKs on the day range and note length |
| `trip_reminders` | `(trip_id, start_date)` PK, `sent_at` | "this reminder went out": the exactly-once claim |
| `user_settings` | `trip_reminders` (default on) | |

The migration also:
- adds `TRIP_DATES_CHANGED`, `STOP_SCHEDULED` and `STOP_NOTE_CHANGED` to `activity_kind` (in an autocommit block);
- backfills `visited_at = updated_at` for stops already ticked (the trigger logs them, so phones pull the new field);
- downgrades by rebuilding `activity_kind`.

**New sync operations** (`/me/sync/push`):

| Operation | Fields | Rules (REJECTED reasons) |
| --- | --- | --- |
| `SET_TRIP_DATES` | `tripId`, `startDate`, `endDate` (both null = no dates) | EDIT; `TRIP_TOO_LONG` (> 30 days). One date alone or end < start: 422 |
| `SET_STOP_DAY` | `stopId`, `dayIndex` (1–30 or null) | EDIT; `TRIP_HAS_NO_DATES`, `DAY_OUT_OF_RANGE` |
| `SET_STOP_NOTE` | `stopId`, `note` (≤ 500, trimmed; "" or null removes) | EDIT |
| `SET_STOP_VISITED` | + optional `visitedAt` (with an offset) | a time in the future is taken as now |

- **Shortening the trip** (or removing its dates) moves the stops past the new last day back to "not scheduled". The server makes those changes itself, and the change_log trigger syncs them like any edit.
- **Moving the trip** (same length, other dates) keeps every stop's day: days are numbers, not dates.
- The operation hash now leaves out nulls, so an operation stored before the upgrade still matches its retry.

**Records:**
- `TripRecord` has `startDate` / `endDate`;
- `StopRecord` has `dayIndex`, `note` and `visitedAt`;
- `GET /me/trips` and `GET /me/trips/{id}` add `status` (NO_DATES / UPCOMING / ONGOING / FINISHED), `dayCount` and `currentDay`, computed **today in the city**. They aren't in the pull because they change at midnight without any edit.

**Planning endpoints** (`app/api/routes/planning.py`):

| Method | Path | Who | What |
| --- | --- | --- | --- |
| GET | `/me/trips/{id}/route?day=` | any member | stops in order, legs (`distanceM`, `walkingM`, `walkingMinutes`), totals |
| POST | `/me/trips/{id}/optimize` | owner, editors | `{dayIndex?, startStopId?}` → `order`, `before`, `after`, `savedM`, MOVE_STOP `operations` |
| POST | `/me/trips/{id}/split-days` | owner, editors | `days` (stops in walking order + totals), SET_STOP_DAY + MOVE_STOP `operations` |

Errors: `409 TRIP_HAS_NO_DATES`, `422 DAY_OUT_OF_RANGE`, `422 START_STOP_NOT_FOUND`, `403 INSUFFICIENT_ROLE` (a viewer asking for a proposal), `404` for strangers.

**The algorithms** (pure, in `app/domain/`):
- `route_planning.py`:
  - haversine distances;
  - the walking estimate: × 1.3 detour, 80 m a minute, minutes rounded up from the TOTAL;
  - nearest neighbour, then 2-opt with a fixed start and an open end;
  - the shorter of "2-opt on nearest neighbour" and "2-opt on your own order";
  - split-days as **route first, cluster second**: one good route, cut into balanced consecutive pieces.
- `reorder.py`: the **fewest MOVE_STOPs** for a new order. The stops on the longest increasing subsequence of current keys stay; the others get keys in their gaps.
- `fractional_index.keys_between()`: n keys in one gap by **bisection**, so the keys stay short.
- `trip_days.py`: day counts, status, "today in the city", when the reminder is due, "12–14 May".

**The reminder** (`app/jobs/reminder_jobs.py`): an arq **cron job** at minutes 0, 15, 30 and 45, and once when the worker starts. It runs in four steps:
1. find live trips starting between UTC today and UTC today + 2, with no `trip_reminders` row for their start date (the partial index);
2. keep those where it's 18:00 to midnight in the city, the day before;
3. claim with `INSERT … ON CONFLICT DO NOTHING`, push to every member with `tripReminders` on, then commit;
4. the message is "Your trip to Lisbon starts tomorrow · 2 stops planned for day 1", with data `{"type": "TRIP_REMINDER", "tripId"}`.

iOS has no push, so its app schedules the same reminder as a local notification from `startDate` and the city's `timeZone`.

**Activity:**
- "Sara set the dates to 12–14 May"
- "Sara moved Gulbenkian Museum to day 2" / "Sara unscheduled Belém Tower"
- "Sara edited the note on Gulbenkian Museum" / "Sara removed the note on Gulbenkian Museum"

**Demo:** the Lisbon trip is on 12–13 May 2027. Belém and Time Out Market are on day 1; the Gulbenkian is on day 2, with a note ("Closed on Tuesdays").

**Tests:** 362 (73 new):
- `test_trip_days.py` (17): days, status, and the reminder time in Lisbon (summer and winter), Tokyo, New York and Kolkata (+5:30);
- `test_route_planning.py` (22): Hypothesis properties of the optimizer (permutation, fixed start, never worse than the current order or nearest neighbour, a true 2-opt local optimum), a brute-force comparison for ≤ 7 stops, split-days properties, LIS against brute force, fewest moves, 100 stops in milliseconds;
- `test_trip_planning_ops.py` (15): the new operations, the pull, the city's `currentDay`, `visitedAt`, and the stable hash;
- `test_trip_planning_api.py` (10): route, optimize and split-days, applied through the push like the app does, plus access by role;
- `test_trip_reminders.py` (9): 18:00 local, Tokyo vs Lisbon, too late after midnight, settings, new dates, deleted trips, two workers at once.

## 🧠 Backend Concepts Demonstrated

- **Calendar dates vs instants.** A trip day is a `DATE` in the city's calendar, not a UTC timestamp. Only "what's today?" needs a zone, and it's the city's (`zoneinfo` handles daylight saving).
- **Relative days.** `day_index` instead of a date per stop: moving a trip changes 1 row, not 100.
- **Server-derived changes still sync.** Shortening the trip unschedules stops in the same transaction; the trigger logs them, so every phone gets them.
- **Proposals, not mutations.** The server returns ready-to-push operations; the app applies them through the one write path. Undo, offline, history and push all keep working.
- **Heuristics for NP-hard problems.** Nearest neighbour (fast and greedy) plus 2-opt (local repair). Bounded input (≤ 100 stops) keeps it fast enough for the event loop.
- **Route first, cluster second.** A classic vehicle-routing heuristic: one tour, cut into pieces.
- **Minimal edits (LIS).** The same idea as DiffUtil: keep the longest already-ordered run, move the rest.
- **Property-based testing of algorithms.** Invariants (permutation, fixed start, local optimum) plus a brute-force oracle on small inputs.
- **Cron in a job queue, exactly once.** Run often and ask "is it due in this city?" instead of scheduling per trip. A claim row with `ON CONFLICT DO NOTHING` makes duplicates harmless.
- **Client timestamps, clamped.** `visitedAt` comes from the phone (offline-first), but never from the future.
- **Backward-compatible idempotency keys.** Adding an optional field must not change the hash of old operations.

## 🔄 Data Flow

**Optimize, then apply:**
```
App   POST /me/trips/T/optimize {}
        VIEW? EDIT? -> live stops in order -> optimize_order (NN + 2-opt, x2, keep the shorter)
        -> new_keys(LIS): only Luxembourg moves -> 200 {order, before, after, savedM, operations:[MOVE_STOP]}
App   shows "Save 1.5 km?" -> Apply
App   POST /me/sync/push [{opId, type: MOVE_STOP, stopId, sortKey}]
        lock T -> EDIT -> new key -> trip_activity "Sara moved Luxembourg" -> COMMIT -> coalesced push to others
Others  pull: STOP with the new sortKey
```

**Shorten the trip:**
```
SET_TRIP_DATES 12-13 May (was 12-14)
  lock T -> dates -> stops with dayIndex 3 -> NULL (trigger logs each)
  -> trip_activity "set the dates to 12–13 May" -> COMMIT
pull: TRIP (new dates) + STOP (dayIndex null) for each unscheduled stop
```

**The reminder:**
```
cron run at 10:00Z (19:00 in Tokyo, 10:00 in Lisbon): due_reminders(now)
  Tokyo trip starting 5 Dec: past 18:00 on 4 Dec in Tokyo -> due
  Lisbon trip starting 5 Dec: only 10:00 in Lisbon -> not yet (due at 18:00Z)
  INSERT trip_reminders (T, 2026-12-05) ON CONFLICT DO NOTHING RETURNING -> claimed
  members with tripReminders on -> deliver("Tokyo", "Your trip to Tokyo starts tomorrow") -> COMMIT
next run: the row exists -> not a candidate
```

## 📁 Important Files

| File | What |
| --- | --- |
| `app/domain/trip_days.py` | dates in the city's clock, status, reminder time, date ranges in words |
| `app/domain/route_planning.py` | distances, walking estimate, nearest neighbour, 2-opt, split-days |
| `app/domain/reorder.py` | the fewest MOVE_STOPs (LIS) |
| `app/domain/fractional_index.py` | + `keys_between` (bisection) |
| `app/services/planning_service.py` | route / optimize / split-days |
| `app/api/routes/planning.py` | the three endpoints |
| `app/services/sync_push.py` | the new operations, `visitedAt`, the null-free hash |
| `app/services/trip_service.py` | dates in records; `status` / `currentDay` in the reads |
| `app/jobs/reminder_jobs.py`, `app/jobs/worker.py` | the cron job and its registration |
| `app/schemas/planning.py`, `app/schemas/sync.py` | proposal shapes, new operations and fields |
| `alembic/versions/…0277aa63fb74…` | the migration |

## 🧩 Important Classes

| Class / function | Role |
| --- | --- |
| `optimize_order` | best of 2-opt(nearest neighbour) and 2-opt(current order), start fixed |
| `two_opt` / `two_opt_gain` | reverse a segment when the two changed legs get shorter |
| `split_into_days` / `balanced_sizes` | route first, cluster second; sizes differ by at most one |
| `new_keys` / `longest_increasing_positions` | which stops keep their keys, and new keys for the rest |
| `keys_between` | n short keys in one gap |
| `PlanningService` | loads the stops in scope, checks role and day, shapes the proposal |
| `SetTripDatesOp`, `SetStopDayOp`, `SetStopNoteOp` | the new operations (shape checks in the model, rules in the service) |
| `TripTiming` | `status`, `dayCount`, `currentDay` at read time |
| `due_reminders` / `send_trip_reminders` | candidates by date range, filtered by city time, claimed once |
| `TripReminder` | the claim row, per start date |

## 🎤 Interview Notes

- **"How do you store a trip's dates for users in different time zones?"** As calendar dates in the destination's zone (a `DATE` plus the city's IANA zone). An instant would show different days on different phones. Only "is it today?" needs the zone.
- **"How would you schedule 'starts tomorrow at 6 pm local time' for millions of trips?"** Not one job per trip (they go stale when dates change). A frequent cron asks an indexed question ("trips starting in this narrow date range, not yet reminded"), filters by each city's local time, and claims each reminder with a unique row. Duplicates and overlapping runs are harmless; a moved trip gets a new claim.
- **"Your route optimizer: how good is it, and how fast?"** Nearest neighbour then 2-opt, the better of two starts. Typically within ~5 % of optimal. 100 stops take about 6 ms. Properties are checked with Hypothesis, and the result is compared with brute force on small trips.
- **"Why doesn't the server just apply the optimized order?"** One write path: the proposal is ordinary operations, so permissions, locking, history, notifications, offline queueing and undo all work unchanged, and the user decides.
- **"How do you reorder a list with the fewest writes?"** Keep the longest increasing subsequence of the current sort keys and give the others keys in the gaps. Fractional keys make every move one row.
- **"How do you test a heuristic?"** Invariants (a valid permutation, the fixed start, never worse than the input, no improving 2-opt move left), a brute-force oracle for small n, and a timing bound.
- **"Accepting timestamps from clients?"** Yes for offline-first facts ("ticked at 10:15"), but clamp to now: a wrong phone clock mustn't put events in the future.

## ✅ Learning Checklist

- [ ] I can explain why trip dates are `DATE`s in the city's calendar, and where the time zone is used.
- [ ] I know why stops have a day NUMBER instead of a date.
- [ ] I can trace what happens to stops when a trip gets shorter, and how phones find out.
- [ ] I can draw a 2-opt move and say which two legs change.
- [ ] I can explain "route first, cluster second" and why it gives neighbourhoods.
- [ ] I can explain why the optimizer runs 2-opt twice and keeps the shorter result.
- [ ] I know how the LIS gives the fewest MOVE_STOPs, and when it falls back to fresh keys.
- [ ] I can explain why the reminder job runs every 15 minutes, and how it sends exactly once.
- [ ] I know why the operation hash now leaves out nulls.

## 🔮 Future Improvements

- **Real walking routes:** a routing engine (OSRM on OpenStreetMap, or a paid API) for street distances and directions, cached per pair of places.
- **Stale proposals:** a proposal could carry a fingerprint of the stop order. On Apply, the app re-asks if another editor changed the trip in between (today the moves still apply, possibly giving a mixed order).
- **Smarter optimize:** keep visited stops in place ("optimize the rest of today"); Or-opt moves on top of 2-opt; opening hours ("Gulbenkian closed on Tuesdays" as data, not a note).
  - *Update (Phase 7):* a Hypothesis run found a trip where 2-opt alone was 14 % longer than the best order. The optimizer is now exact up to 8 stops (`best_order_exact`, ~1.5 ms) and adds Or-opt moves above that (`heuristic_order`, exact on 397 of 400 seeded trips). See [PHASE_7_SUMMARY.md](PHASE_7_SUMMARY.md).
- **Split by time, not count:** balance days by walking time plus a visit duration per category.
- **Reminder lead time as a setting** ("the morning of", "2 days before"), and a "day N starts" morning push during the trip.
- **CPU isolation:** if trips grew to thousands of stops, run the optimizer in a thread or a worker job.
