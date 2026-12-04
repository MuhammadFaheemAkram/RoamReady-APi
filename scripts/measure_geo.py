"""
MEASURE, DON'T GUESS: what the spatial and trigram indexes buy at scale.

    python -m scripts.measure_geo                 1,000,000 places (about 1-2 minutes)
    python -m scripts.measure_geo --places 200000

Runs on the TEST database (TEST_DATABASE_URL), never the real one: it builds
fresh tables, imports the real catalog, adds generated places, measures, and
drops everything again. Don't run the test suite at the same time (both
rebuild the same tables).

WHAT IT GENERATES
  80 % of the places within ~30 km of the 8 real cities (cities are dense),
  20 % anywhere on Earth. Names are 2 words from a small list plus a random
  5-letter word ("Garden Bridge kqxzv"), so trigram search has real work to do.

WHAT IT MEASURES (each query 5 times, the median of EXPLAIN ANALYZE's time)
  1. nearby: ST_DWithin 2 km around Rossio, nearest 20     with / without the GiST index
     and the WRONG way, `WHERE ST_Distance(...) < 2000`     (can't use the index)
  2. nearest 20, no radius: ORDER BY location <-> point     (KNN through the GiST index)
  3. search: roam_fold('eifel') <% roam_fold(name)         with / without the GIN index
     (a rare word, and 'musem': a typo of a word in ~7 % of the names)
  4. locate: ST_Covers on 8 city boxes                      (tiny table: a plain scan wins)

"Without the index" = the same query with enable_indexscan / enable_bitmapscan
switched OFF for one transaction: PostgreSQL must then read every row.
"""

import argparse
import asyncio
import json
import statistics
import time

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import settings

ROSSIO_POINT = "ST_SetSRID(ST_MakePoint(-9.1394, 38.7139), 4326)::geography"
RUNS = 5

# One INSERT ... SELECT does the whole job inside PostgreSQL: no million
# Python objects, no million round trips.
GENERATE_PLACES_SQL = """
WITH words AS (
    SELECT ARRAY['Museum','Tower','Market','Park','Garden','Temple','Bridge','Cafe','Gallery','Square',
                 'Palace','Church','Harbour','Castle','Beach','Library','Theatre','Station','Fountain','Hill',
                 'Old','Royal','Grand','Little','Blue','Golden','Green','Hidden','North','River'] AS list
),
cities AS (
    SELECT array_agg(id ORDER BY id) AS ids, array_agg(latitude ORDER BY id) AS lats,
           array_agg(longitude ORDER BY id) AS lngs
    FROM cities
),
raw AS (
    SELECT n,
           1 + (n % 8) AS city_index,
           random() < 0.8 AS near_city,
           random() AS r1, random() AS r2, random() AS r3, random() AS r4
    FROM generate_series(1, :count) AS n
)
INSERT INTO places (id, city_id, name, description, category, image_url, rating,
                    latitude, longitude, status, created_at, updated_at)
SELECT
    'gen-' || raw.n,
    cities.ids[raw.city_index],
    words.list[1 + floor(raw.r3 * 30)::int] || ' ' || words.list[1 + floor(raw.r4 * 30)::int] || ' '
        || substr(md5(raw.n::text), 1, 5),
    'A generated place for measuring.',
    'LANDMARK',
    'https://example.com/generated.jpg',
    round((raw.r3 * 5)::numeric, 1),
    CASE WHEN raw.near_city THEN cities.lats[raw.city_index] + (raw.r1 - 0.5) * 0.6
         ELSE (raw.r1 - 0.5) * 170 END,
    CASE WHEN raw.near_city THEN cities.lngs[raw.city_index] + (raw.r2 - 0.5) * 0.6
         ELSE (raw.r2 - 0.5) * 358 END,
    'ACTIVE', now(), now()
FROM raw, words, cities
"""


async def median_ms(connection: AsyncConnection, sql: str, without_indexes: bool = False) -> tuple[float, str]:
    """Run EXPLAIN ANALYZE `RUNS` times; return the median time and the plan's top node."""
    timings = []
    top_node = ""
    for _ in range(RUNS):
        transaction = await connection.begin()
        if without_indexes:
            # SET LOCAL: only for this transaction.
            await connection.execute(text("SET LOCAL enable_indexscan = off"))
            await connection.execute(text("SET LOCAL enable_bitmapscan = off"))
        await connection.execute(text("SELECT set_config('pg_trgm.word_similarity_threshold', '0.5', true)"))
        result = await connection.scalar(text(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}"))
        await transaction.rollback()
        plan = result[0] if isinstance(result, list) else json.loads(result)[0]
        timings.append(plan["Execution Time"])
        top_node = describe_plan(plan["Plan"])
    return statistics.median(timings), top_node


def describe_plan(node: dict) -> str:
    """The scan that actually reads the table: 'Index Scan using ix_places_location', 'Seq Scan'..."""
    if "Scan" in node["Node Type"]:
        name = node["Node Type"]
        if "Index Name" in node:
            name = f"{name} using {node['Index Name']}"
        elif node["Node Type"] == "Bitmap Heap Scan":
            # The index is named one level down, in the Bitmap Index Scan.
            name = f"{name} <- {describe_plan(node['Plans'][0])}"
        return name
    for child in node.get("Plans", []):
        found = describe_plan(child)
        if found:
            return found
    return node["Node Type"]


async def measure(connection: AsyncConnection) -> list[tuple[str, float, str]]:
    rows = []

    nearby = f"""
        SELECT id, ST_Distance(location, {ROSSIO_POINT}) AS d FROM places
        WHERE status = 'ACTIVE' AND ST_DWithin(location, {ROSSIO_POINT}, 2000)
        ORDER BY d, id LIMIT 20"""
    nearby_wrong = f"""
        SELECT id, ST_Distance(location, {ROSSIO_POINT}) AS d FROM places
        WHERE status = 'ACTIVE' AND ST_Distance(location, {ROSSIO_POINT}) < 2000
        ORDER BY d, id LIMIT 20"""
    knn = f"SELECT id FROM places ORDER BY location <-> {ROSSIO_POINT} LIMIT 20"
    search_rare = """
        SELECT id, word_similarity(roam_fold('eifel'), roam_fold(name)) AS s FROM places
        WHERE roam_fold('eifel') <% roam_fold(name) ORDER BY s DESC, id LIMIT 10"""
    # A typo of a COMMON word: about 1 name in 15 contains "Museum".
    search_common = """
        SELECT id, word_similarity(roam_fold('musem'), roam_fold(name)) AS s FROM places
        WHERE roam_fold('musem') <% roam_fold(name) ORDER BY s DESC, id LIMIT 10"""
    locate = f"""
        SELECT id FROM cities
        WHERE ST_Covers(bounds, {ROSSIO_POINT}) OR ST_DWithin(location, {ROSSIO_POINT}, 50000)
        ORDER BY ST_Covers(bounds, {ROSSIO_POINT}) DESC, ST_Distance(location, {ROSSIO_POINT}) LIMIT 1"""

    cases = [
        ("nearby 2 km, ST_DWithin (GiST index)", nearby, False),
        ("nearby 2 km, ST_DWithin, indexes OFF", nearby, True),
        ("nearby 2 km, ST_Distance < 2000 (wrong way)", nearby_wrong, False),
        ("nearest 20, KNN <-> (GiST index)", knn, False),
        ("search 'eifel' (rare), GIN trigram index", search_rare, False),
        ("search 'eifel' (rare), indexes OFF", search_rare, True),
        ("search 'musem' (common), GIN trigram index", search_common, False),
        ("search 'musem' (common), indexes OFF", search_common, True),
        ("locate, 8 city boxes", locate, False),
    ]
    for label, sql, without_indexes in cases:
        milliseconds, plan = await median_ms(connection, sql, without_indexes)
        rows.append((label, milliseconds, plan))
        print(f"  {label:<46} {milliseconds:>10.2f} ms   {plan}")
    return rows


async def main(place_count: int) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.config import PROJECT_ROOT
    from app.domain.content import load_content
    from app.models import Base
    from app.services.catalog_import import import_content

    if settings.test_database_url is None or settings.test_database_url == settings.database_url:
        raise SystemExit("Set TEST_DATABASE_URL (a separate database): this script drops its tables.")

    engine = create_async_engine(settings.test_database_url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)

    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        await import_content(session, load_content(PROJECT_ROOT / "content"))

    try:
        print(f"Generating {place_count:,} places...")
        started = time.monotonic()
        async with engine.begin() as connection:
            await connection.execute(text(GENERATE_PLACES_SQL), {"count": place_count})
        print(f"  inserted in {time.monotonic() - started:.1f} s (the indexes are updated row by row)")
        async with engine.connect() as connection:
            await connection.execute(text("COMMIT"))
            await connection.execute(text("VACUUM ANALYZE places"))  # fresh statistics for the planner
            await connection.execute(text("ANALYZE cities"))
            sizes = await connection.execute(
                text(
                    "SELECT pg_size_pretty(pg_relation_size('places')), "
                    "pg_size_pretty(pg_relation_size('ix_places_location')), "
                    "pg_size_pretty(pg_relation_size('ix_places_name_trgm'))"
                )
            )
            table_size, gist_size, gin_size = sizes.one()
            print(f"  table {table_size}, GiST index {gist_size}, GIN trigram index {gin_size}")

        print(f"\nMedian of {RUNS} runs (EXPLAIN ANALYZE execution time):")
        async with engine.connect() as connection:
            await measure(connection)
    finally:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()
        print("\nCleaned up (test tables dropped).")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--places", type=int, default=1_000_000)
    arguments = parser.parse_args()
    asyncio.run(main(arguments.places))
