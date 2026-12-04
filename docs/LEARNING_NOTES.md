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
