# Phase 2 Summary: Geo Queries and Search

## 🎯 Phase Goal

Answer the questions a travel app asks about **where**:
- "what's near me?" (places within a radius, nearest first, with distances);
- "which city am I in?" (so the app can open the right city on launch);
- "find *eifel*" (search that forgives typos and accents, and prefers what's near you).

Then **prove** the answers two ways: measure what the indexes buy on a million places, and check PostGIS against an independent Python formula on hundreds of random cases (Hypothesis).

## 🧱 What Was Implemented

**City bounds (content, model, migration):**
- Each `content/cities/*.yaml` has a `bounds` box: `south`, `west`, `north`, `east`.
- New content checks:
  - the edges are in order;
  - the centre is inside the box;
  - every place is inside the box.
  - A misplaced pin gets ONE message: a pin 7,000 km away gets "swapped? lost minus sign?", not also "outside the box".
- `cities` gains 4 plain columns plus `bounds geography(Polygon, 4326)`, GENERATED from them (`ST_MakeEnvelope`), with a GiST index and a CHECK that the edges are in order.
- Migration `2319f37d5580` uses the 3-step pattern for a new NOT NULL column on a table that already has rows:
  1. add the columns as nullable;
  2. backfill a placeholder box (±0.15° around the centre) and set `content_hash = 'needs-import'`;
  3. set the columns NOT NULL.
  - Blanking the hash matters: without it, the next import would see unchanged files and keep the placeholder boxes forever. I found this with a downgrade/upgrade round trip.

**Nearby: `GET /places/nearby?lat=&lng=&radiusM=2000&category=&limit=20`:**
- `ST_DWithin(location, point, radius)` (index-assisted), ordered by `ST_Distance`, then id.
- Each place adds `cityName` and `distanceM` (whole metres).
- Limits: radius 1 m to 50 km; limit 1 to 50; lat −90..90, lng −180..180 (`nan` is a 422).

**Locate: `GET /cities/locate?lat=&lng=` (one query):**
- `WHERE ST_Covers(bounds, point) OR ST_DWithin(location, point, 50 km)`, ordered by inside-first, then the nearest centre.
- `{"match": "INSIDE" | "NEARBY" | "NONE", "city": {...} | null, "distanceM": int | null}`.
- Always 200: "not in any city" is an answer, not an error.

**Search: `GET /search?q=&lat=&lng=&limit=10`:**
- **pg_trgm:** `roam_fold(:q) <% roam_fold(name)` uses the GIN trigram index; `word_similarity` gives the score.
- **unaccent:** `roam_fold(text)` = `lower(unaccent(text))`, an IMMUTABLE wrapper so it can be indexed. "GÜELL" finds Park Güell.
- **Threshold 0.5,** set per transaction (`set_config(..., true)`), calibrated on the catalog's names (table below).
- **Cities** match by name OR country ("japan" → Kyoto, Tokyo).
- **Near-me bonus** when lat/lng are sent: `score = similarity + 0.25 / (1 + km / 5)`.
- The response is grouped: `{query, cities: [... score], places: [... cityName, score, distanceM]}`.
- 422 when `q` is under 2 or over 100 characters after trimming, or when only one of lat/lng is sent.

**For all three:**
- `Cache-Control: private, max-age=60`, with no ETag (see Design notes).
- One shared rate limit: 120 a minute per IP address, as a router-level dependency.
- The geo routers are included BEFORE the catalog router, so `/cities/locate` isn't read as `/cities/{city_id}`.
- `locate`, `nearby` and `search` are refused as city or place ids in the content files.

**Measurement:** `scripts/measure_geo.py` uses the TEST database and cleans up after itself:
- it generates 1M places (80 % around the 8 cities, 20 % worldwide);
- it reports the median of 5 runs of `EXPLAIN ANALYZE` (table below).

**Measured at 1,000,000 places** (Postgres.app on this Mac; median of 5):
- table 217 MB, GiST index 70 MB, GIN trigram index 55 MB;
- the inserts took 32 s.

| Query | Time | Plan |
| --- | --- | --- |
| nearby 2 km, `ST_DWithin` | **1.08 ms** | Index Scan `ix_places_location` |
| the same, indexes off | 251 ms | Seq Scan |
| `ST_Distance(...) < 2000` (the wrong way) | 269 ms | Seq Scan (can't use the index) |
| nearest 20, KNN `<->` | 2.09 ms | Index Scan `ix_places_location` |
| search "eifel" (a rare word) | **0.02 ms** | Bitmap Index Scan `ix_places_name_trgm` |
| the same, indexes off | 843 ms | Seq Scan |
| search "musem" (a typo of a word in ~7 % of names) | 150 ms | Bitmap Index Scan `ix_places_name_trgm` |
| the same, indexes off | 900 ms | Seq Scan |
| locate (8 city boxes) | 0.01 ms | Bitmap Index Scan `ix_cities_bounds` |

**Reading the table:**
- **The spatial index:** ~230× for nearby.
- **The trigram index:** huge for a distinctive word, only ~6× for a common one. The index finds ~65,000 candidates, and each must be rechecked and scored.
  - That's the limit of trigram search at scale. The 29-place catalog (or even 100,000 places) is far from it. Future Improvements lists what would help.

**Threshold calibration** (`word_similarity`, on the real names):

| Query → name | Score | At 0.5 |
| --- | --- | --- |
| colloseum → Colosseum | 0.54 | match |
| eifel → Eiffel Tower | 0.63 | match |
| sensoji → Senso-ji Temple | 0.63 | match |
| picaso → Picasso Museum | 0.71 | match |
| central park → Park Güell | 0.38 | no match ✓ |

**Sphere vs ellipsoid** (why the property tests allow 0.6 %):

| Path | PostGIS (WGS 84) | Haversine (sphere) |
| --- | --- | --- |
| 1° of longitude along the equator | 111,319.5 m | 111,195.1 m (−0.11 %) |
| 1° of latitude at the pole | 111,693.9 m | 111,195.1 m (−0.45 %) |

**Tests:** 159 (73 new):

| File | Tests |
| --- | --- |
| auth | 15 |
| devices | 13 |
| account | 8 |
| content | 30 (+9: bounds, reserved ids) |
| import | 11 |
| catalog API | 18 |
| **geo** | **31** (nearby, locate, route order, rate limit) |
| **search** | **29** (typos, accents, near-me, 422s, threshold scope) |
| **geo properties** | **4** Hypothesis rules × 150 cases each |

**Sabotage checks:**
- Routers in the wrong order: all 31 geo tests fail (`/cities/locate` → "City not found").
- Tolerance cut to 0.05 %: Hypothesis shrinks the failure to `(0, 0) → (0, 1)`, one degree along the equator, where the sphere is 0.11 % short.

**Improvements I added beyond the plan:**
- **`match` = INSIDE / NEARBY / NONE.** The app can say "You're in Lisbon" vs "Near Lisbon (23 km)". Leaving the city blank is a normal state, not an error.
- **Inside beats a nearer centre.** Overlapping boxes go to the nearer centre. Both cases are tested with a made-up neighbouring city.
- **Cities match by country** in search.
- **The cleaned-up query is echoed back** (`"  eiffel   tower "` → `"eiffel tower"`), so the app can show what was searched.
- **Reserved words as ids.** These are refused in the content files, so a future "Search" city can't hide behind a route.
- **The threshold is transaction-local.** A test proves the pooled connection goes back to 0.6 after COMMIT.
- **A rate limit on the public geo endpoints.** They're the only public endpoints that cost a real query per call and can't be cached by a CDN.

**Changed from the plan:**
- **Nearby orders by `ST_Distance` inside an `ST_DWithin` radius, not by KNN `<->`.**
  - With a radius, the index already narrowed the rows to the circle, and the exact sort of those rows is cheap (1.1 ms at 1M places).
  - KNN is the tool for "the nearest N, however far". I measured it (2.1 ms) and listed it under Future Improvements.

## 🧠 Backend Concepts Demonstrated

1. **Index-assisted spatial predicates:** `ST_DWithin` and `ST_Covers` can use GiST; `ST_Distance(...) < r` can't.
2. **Bounding boxes first, exact maths second:** how a GiST index answers "near" (a cheap filter, then a recheck).
3. **Geodesic edges:** a `geography` polygon's edges are great-circle arcs, not lines of latitude. Lisbon's south edge bows ~3 m north; checked in SQL.
4. **KNN ordering** with `<->` vs radius + sort.
5. **Trigrams:** similarity vs **word similarity**; the `<%` operator, the threshold, and the GIN index.
6. **Expression indexes** and **IMMUTABLE wrapper functions** (`unaccent` is only STABLE, so it can't be indexed directly).
7. **Transaction-scoped settings** (`set_config(name, value, true)` / `SET LOCAL`) with a connection pool.
8. **A ranking formula** that blends text relevance and distance.
9. **Router order** in FastAPI and reserved path words.
10. **Private vs public caching** for location-dependent answers.
11. **Rate limiting as a router dependency.**
12. **The 3-step NOT NULL migration,** and why the backfill must also invalidate the content hash.
13. **Property-based testing (Hypothesis):** rules, generated cases, shrinking, and a saved example database.
14. **Measuring with `EXPLAIN ANALYZE`:** medians, switching index scans off per transaction, index sizes.

## 🔄 Data Flow

**`GET /places/nearby?lat=38.7139&lng=-9.1394&radiusM=3000`:**
1. FastAPI validates the ranges (a bad value is a 422 before any SQL).
2. The router's `geo_rate_limit` dependency counts the request for the IP and COMMITs (over the limit: 429 with `Retry-After`).
3. `GeoService.nearby` sends one query:
   ```sql
   SELECT places.*, cities.name, round(ST_Distance(places.location, :pt))::int AS distance_m
   FROM places JOIN cities ON cities.id = places.city_id
   WHERE places.status = 'ACTIVE' AND ST_DWithin(places.location, :pt, 3000)
   ORDER BY distance_m, places.id LIMIT 20
   ```
   `:pt` is `ST_SetSRID(ST_MakePoint(:lng, :lat), 4326)::geography`, built from bound parameters, never from text.
4. The answer is 200 with `[{"id": "time-out-market", "distanceM": 961, "cityName": "Lisbon", ...}, ...]` and `Cache-Control: private, max-age=60`.

**`GET /cities/locate`:**
- One query: inside-or-within-50 km, `ORDER BY inside DESC, distance, id LIMIT 1` → INSIDE / NEARBY.
- No row → NONE.

**`GET /search?q=museum&lat=…&lng=…`:**
1. Trim the query and collapse its spaces; check its length and the lat/lng pair.
2. `set_config('pg_trgm.word_similarity_threshold', '0.5', true)`.
3. Cities: name `<%` OR country `<%`; score = the better `word_similarity` (+ the bonus).
4. Places: name `<%` (GIN); score = `word_similarity` + the bonus; `ORDER BY score DESC, name, id`.

## 📁 Important Files

| File | What |
| --- | --- |
| `app/services/geo_service.py` | nearby, locate |
| `app/services/search_service.py` | trigram search, the threshold, the near-me bonus |
| `app/api/routes/geo.py`, `routes/search.py` | the three public endpoints |
| `app/api/router.py` | geo routers before the catalog's |
| `app/api/deps.py` | `geo_rate_limit`, `GeoServiceDep`, `SearchServiceDep` |
| `app/schemas/geo.py` | `NearbyPlace`, `LocateResponse`, `SearchResponse` |
| `app/models/catalog.py` | `bounds` columns, `ROAM_FOLD_SQL`, the trigram index |
| `app/models/geo.py` | `BOX_FROM_BOUNDS`, `make_point()` |
| `app/domain/content.py` | `BoundsContent`, the bounds checks, `RESERVED_IDS` |
| `alembic/versions/..._city_bounds_and_name_search.py` | the 3-step migration, unaccent, `roam_fold`, GIN |
| `scripts/measure_geo.py` | the 1M-place measurement |
| `tests/test_geo_properties.py` | the Hypothesis rules |

## 🧩 Important Classes

- **`GeoService`:** `nearby(lat, lng, radius_m, category, limit)` and `locate(lat, lng)`.
- **`SearchService`:** `search(query, lat, lng, limit)`, plus `_search_cities`, `_search_places` and `_near_me_bonus`.
- **`BoundsContent`:** the box in the content files; `contains(lat, lng)`.
- **`LocateMatch`:** INSIDE / NEARBY / NONE.
- **`NearbyPlace`, `CitySearchHit`, `PlaceSearchHit`:** the catalog responses plus distance, city name and score.

## 🎤 Interview Notes

- **"Find everything within 2 km of a point, fast."**
  - `geography` + GiST + `ST_DWithin`.
  - Never `ST_Distance < r` in a WHERE: same rows, no index (measured: 1 ms vs 269 ms at 1M).
- **"Nearest 10, no radius?"**
  - KNN: `ORDER BY location <-> point LIMIT 10`. The GiST index walks outwards, so it doesn't sort the table.
- **"How does a spatial index work?"**
  - Nested bounding boxes (an R-tree on GiST).
  - The index gives candidates whose boxes are close; the exact distance rechecks only those.
- **"Which city is the user in?"**
  - A polygon per city with `ST_Covers`, falling back to the nearest centre within 50 km, in one ordered query.
  - Real products use proper boundaries: OSM admin areas or a reverse geocoder.
- **"Search with typos?"**
  - pg_trgm `word_similarity` + `<%` with a GIN index, with the threshold calibrated on real data, not guessed.
  - Accents through an IMMUTABLE `unaccent` wrapper used in an expression index.
- **"Why can't you index `unaccent(name)` directly?"**
  - It's STABLE: its result depends on a dictionary that could change. Index expressions must be IMMUTABLE.
  - A wrapper declared IMMUTABLE that names the dictionary explicitly is the standard recipe. If the dictionary ever changes, you REINDEX.
- **"How do you combine relevance and distance?"**
  - Score = similarity + a bounded, decaying distance bonus (max 0.25, half at 5 km).
  - A clearly better text match still wins.
- **"How did you test geography code?"**
  - Property tests against an independent haversine implementation, with tolerance for the ellipsoid.
  - Brute-force comparison for nearby and locate.
  - Hypothesis found and shrank the equator case when the tolerance was too tight.
- **"Can a CDN cache 'places near me'?"**
  - It shouldn't: the URL contains a position, it's almost never repeated, and it would store people's locations.
  - So `private, max-age=60`.

## ✅ Learning Checklist

- [ ] I can explain why `ST_DWithin` uses the index and `ST_Distance < r` doesn't.
- [ ] I can read `measure_geo.py`'s output and say what each plan node means.
- [ ] I know when to use KNN `<->` and when a radius + sort is fine.
- [ ] I can explain why a geography box's edges aren't lines of latitude, and how the property test copes.
- [ ] I can compute a trigram set by hand and say why "eifel" matches "Eiffel Tower".
- [ ] I can explain IMMUTABLE vs STABLE, and why `roam_fold` exists.
- [ ] I know why the threshold is set with `set_config(..., true)` and what would leak otherwise.
- [ ] I can explain the 3-step NOT NULL migration and the content-hash fix.
- [ ] I can say why `/cities/locate` must be registered before `/cities/{city_id}`.
- [ ] I can write a Hypothesis property test and read a shrunk failure.

## 🔮 Future Improvements

- **Real city boundaries:**
  - OSM administrative polygons (hundreds of points) instead of boxes.
  - Same query, a better shape.
  - Could arrive with Phase 7's OSM import.
- **`?nearest=10` without a radius** via KNN `<->`, for "what's closest, however far" in the countryside.
- **Search at millions of places:**
  - search within the visible map area first (`ST_DWithin` + trigram);
  - require 3+ characters;
  - or move to a search engine (Meilisearch, OpenSearch) with typo tolerance built in.
- **Full-text search on descriptions** (`tsvector`, as in DevJourney) alongside name trigrams.
- **Clustering for a map view:** `ST_SnapToGrid` / `ST_ClusterKMeans` to return "42 places here" bubbles when zoomed out.
- **Search analytics:** log the queries that return nothing (anonymously) to find missing places and new synonyms.
