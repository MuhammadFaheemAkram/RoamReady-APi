"""
IMPORTING the content files into the database.

    content/cities/*.yaml --load_content()--> Content --import_content()--> cities + places

Called by scripts/import_content.py (and by the tests). One import is ONE
transaction:

    1. take the import lock (one import at a time)
    2. load what the database has now (all cities and places, even retired ones)
    3. for each city in the files: compare its content hash with the stored one
         same      -> nothing to do (not even an UPDATE)
         different -> upsert the city and its places, version + 1
         new       -> insert it at version 1
    4. retire what is no longer in the files (a city, or a place of a city)
    5. if ANY city changed: the catalog's version + 1
    6. COMMIT

IDEMPOTENT: run it ten times with the same files and only the first run
changes anything. That's what makes it safe to run on every deploy.

ATOMIC (why one transaction matters)
A phone listing Lisbon's places half-way through an import must never see
some old and some new places. PostgreSQL's MVCC gives that for free: until
COMMIT, every reader keeps seeing the OLD catalog, complete; at COMMIT the
new one appears all at once. Readers never wait. (Android analogy: Room's
withTransaction, which the app's DemoDataInitializer uses for the same reason.)

THE IMPORT LOCK: pg_advisory_xact_lock (from DevJourney)
Two imports at the same moment (two servers starting after a deploy) would
both read "Lisbon is at version 3" and both write version 4. An ADVISORY
lock is a lock on a NUMBER we choose: only one transaction holds it at a
time. The second import waits at step 1 until the first commits, then sees
"same hash" and does nothing. `_xact_` = released at COMMIT/ROLLBACK, so it
can't leak. (tests/test_catalog_import.py runs two imports at once.)

RETIRE, DON'T DELETE
A place removed from the files becomes RETIRED (app/models/enums.py):
hidden from the catalog, kept for the trips that point at it (Phase 3).
If it comes back to the files later, it becomes ACTIVE again.

WHY PER-CITY VERSIONS?
An editor fixes one typo in Rome. With ONE catalog version, every phone
would think everything changed and re-download all 8 cities. With a version
per city, phones re-download Rome only. Phase 6's offline packs are built
on exactly this: one pack per city, rebuilt when its version moves.
"""

import logging
from dataclasses import dataclass, field

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.domain.content import CityContent, Content
from app.models import CatalogState, CatalogStatus, City, Place

logger = logging.getLogger(__name__)

# Any number works, as long as nothing else in this database uses it.
IMPORT_LOCK_KEY = 7_201  # "RoamReady, import"


@dataclass
class ImportResult:
    """What an import did (scripts/import_content.py prints it)."""

    catalog_version: int
    changed: bool
    added_cities: list[str] = field(default_factory=list)
    updated_cities: list[str] = field(default_factory=list)
    retired_cities: list[str] = field(default_factory=list)
    retired_places: list[str] = field(default_factory=list)


def _city_values(city: CityContent, version: int) -> dict:
    """The row of `cities` for one city of the files."""
    return {
        "id": city.id,
        "name": city.name,
        "country": city.country,
        "description": city.description,
        "image_url": city.image_url,
        "travel_tips": list(city.travel_tips),
        "time_zone": city.time_zone,
        "latitude": city.latitude,
        "longitude": city.longitude,
        "bounds_south": city.bounds.south,
        "bounds_west": city.bounds.west,
        "bounds_north": city.bounds.north,
        "bounds_east": city.bounds.east,
        "status": CatalogStatus.ACTIVE,
        "content_hash": city.content_hash(),
        "content_version": version,
    }


def _place_rows(city: CityContent) -> list[dict]:
    rows = []
    for place in city.places:
        rows.append(
            {
                "id": place.id,
                "city_id": city.id,
                "name": place.name,
                "description": place.description,
                "category": place.category,
                "image_url": place.image_url,
                "rating": place.rating,
                "latitude": place.latitude,
                "longitude": place.longitude,
                "status": CatalogStatus.ACTIVE,
            }
        )
    return rows


async def _upsert(db: AsyncSession, model, rows: list[dict]) -> None:
    """
    INSERT ... ON CONFLICT (id) DO UPDATE: insert new rows, overwrite existing ones.
    The generated `location` column is never written: PostgreSQL recomputes
    it whenever latitude or longitude change.
    """
    if not rows:
        return
    statement = insert(model).values(rows)
    columns_to_update = {}
    for column_name in rows[0]:
        if column_name != "id":
            columns_to_update[column_name] = statement.excluded[column_name]
    # ON CONFLICT DO UPDATE is a Core statement: the ORM's onupdate=func.now()
    # doesn't run for it, so updated_at is set here.
    columns_to_update["updated_at"] = clock.utc_now()
    await db.execute(statement.on_conflict_do_update(index_elements=["id"], set_=columns_to_update))


async def import_content(db: AsyncSession, content: Content) -> ImportResult:
    """Write `content` into the database (see the module docstring). Commits."""
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": IMPORT_LOCK_KEY})

    # The single catalog_state row: created by the first import ever.
    state = await db.get(CatalogState, 1, with_for_update=True)
    if state is None:
        state = CatalogState(id=1, version=0)
        db.add(state)
        await db.flush()

    stored_cities: dict[str, City] = {}
    for city in (await db.scalars(select(City))).all():
        stored_cities[city.id] = city

    result = ImportResult(catalog_version=state.version, changed=False)
    ids_in_files: set[str] = set()

    for city in content.cities:
        ids_in_files.add(city.id)
        stored = stored_cities.get(city.id)
        new_hash = city.content_hash()

        if stored is not None and stored.content_hash == new_hash and stored.status == CatalogStatus.ACTIVE:
            continue  # exactly as in the database: nothing to do

        if stored is None:
            version = 1
            result.added_cities.append(city.id)
        else:
            version = stored.content_version + 1
            result.updated_cities.append(city.id)

        await _upsert(db, City, [_city_values(city, version)])
        await _upsert(db, Place, _place_rows(city))

        # Places of this city that are no longer in its file: retire them.
        place_ids = []
        for place in city.places:
            place_ids.append(place.id)
        retired = await db.scalars(
            update(Place)
            .where(Place.city_id == city.id, Place.id.not_in(place_ids), Place.status == CatalogStatus.ACTIVE)
            .values(status=CatalogStatus.RETIRED, updated_at=clock.utc_now())
            .returning(Place.id)
        )
        result.retired_places.extend(retired.all())

    # Cities that are no longer in the files: retire them AND their places.
    for city_id, stored in stored_cities.items():
        if city_id in ids_in_files or stored.status == CatalogStatus.RETIRED:
            continue
        await db.execute(
            update(City)
            .where(City.id == city_id)
            .values(status=CatalogStatus.RETIRED, content_version=stored.content_version + 1, updated_at=clock.utc_now())
        )
        retired = await db.scalars(
            update(Place)
            .where(Place.city_id == city_id, Place.status == CatalogStatus.ACTIVE)
            .values(status=CatalogStatus.RETIRED, updated_at=clock.utc_now())
            .returning(Place.id)
        )
        result.retired_places.extend(retired.all())
        result.retired_cities.append(city_id)

    result.changed = bool(result.added_cities or result.updated_cities or result.retired_cities)
    if not result.changed:
        await db.rollback()  # releases the lock; nothing was written
        return result

    state.version = state.version + 1
    state.updated_at = clock.utc_now()
    result.catalog_version = state.version
    await db.commit()
    logger.info(
        "Catalog version %s: added %s, updated %s, retired %s cities and %s places.",
        state.version,
        result.added_cities,
        result.updated_cities,
        result.retired_cities,
        len(result.retired_places),
    )
    return result
