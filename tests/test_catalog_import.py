"""
Importing the content into the database (app/services/catalog_import.py):
versions, idempotency, retiring, the PostGIS location column, and two
imports at the same time.
"""

import asyncio

from sqlalchemy import select, text

from app.domain.content import CityContent, Content
from app.domain.geo import haversine_m
from app.models import CatalogState, CatalogStatus, City, Place
from tests.conftest import import_catalog, real_content, warm_up_pool


# ---------------------------------------------------------------- helpers


def find_city(content: Content, city_id: str) -> CityContent:
    for city in content.cities:
        if city.id == city_id:
            return city
    raise AssertionError(city_id)


def replace_city(content: Content, new_city: CityContent) -> Content:
    """A copy of `content` with one city swapped (the models are frozen)."""
    cities = []
    for city in content.cities:
        if city.id == new_city.id:
            cities.append(new_city)
        else:
            cities.append(city)
    return Content(cities=cities)


def without_city(content: Content, city_id: str) -> Content:
    cities = []
    for city in content.cities:
        if city.id != city_id:
            cities.append(city)
    return Content(cities=cities)


def rename_place(content: Content, city_id: str, place_id: str, new_name: str) -> Content:
    city = find_city(content, city_id)
    places = []
    for place in city.places:
        if place.id == place_id:
            places.append(place.model_copy(update={"name": new_name}))
        else:
            places.append(place)
    return replace_city(content, city.model_copy(update={"places": places}))


def drop_place(content: Content, city_id: str, place_id: str) -> Content:
    city = find_city(content, city_id)
    places = []
    for place in city.places:
        if place.id != place_id:
            places.append(place)
    return replace_city(content, city.model_copy(update={"places": places}))


async def versions(db) -> dict[str, int]:
    result = {}
    for city in (await db.scalars(select(City))).all():
        result[city.id] = city.content_version
    return result


async def catalog_version(db) -> int:
    return (await db.get(CatalogState, 1)).version


# ---------------------------------------------------------------- first import


async def test_first_import_writes_everything_at_version_1(db):
    result = await import_catalog()
    assert result.changed is True
    assert result.catalog_version == 1
    assert len(result.added_cities) == 8
    assert result.updated_cities == [] and result.retired_places == []

    assert set((await versions(db)).values()) == {1}
    assert len((await db.scalars(select(Place))).all()) == 29


async def test_location_is_computed_by_postgis_longitude_first(db, imported):
    """
    The generated column must hold (x = longitude, y = latitude). ST_X/ST_Y
    read it back; geometry because ST_X doesn't exist for geography.
    """
    row = (
        await db.execute(
            text("SELECT latitude, longitude, ST_Y(location::geometry) AS y, ST_X(location::geometry) AS x FROM places WHERE id = 'belem-tower'")
        )
    ).one()
    assert row.y == row.latitude == 38.6916
    assert row.x == row.longitude == -9.216


async def test_postgis_distances_agree_with_haversine(db, imported):
    """
    PostGIS measures on the ellipsoid, haversine on a sphere: within 0.5 %
    for every place to its city centre. A swapped column or a wrong SRID would
    be off by thousands of km. (Phase 2 tests this with random points.)
    """
    rows = (
        await db.execute(
            text(
                "SELECT p.id, p.latitude, p.longitude, c.latitude AS city_lat, c.longitude AS city_lng, "
                "ST_Distance(p.location, c.location) AS metres FROM places p JOIN cities c ON c.id = p.city_id"
            )
        )
    ).all()
    assert len(rows) == 29
    for row in rows:
        expected = haversine_m(row.city_lat, row.city_lng, row.latitude, row.longitude)
        assert abs(row.metres - expected) <= expected * 0.005, row.id


async def test_the_database_refuses_impossible_coordinates(db, imported):
    from sqlalchemy.exc import IntegrityError

    try:
        await db.execute(text("UPDATE places SET latitude = 95 WHERE id = 'belem-tower'"))
        await db.commit()
        raise AssertionError("the CHECK constraint should have refused latitude 95")
    except IntegrityError as error:
        assert "ck_places_latitude_range" in str(error)
        await db.rollback()


# ---------------------------------------------------------------- idempotency


async def test_importing_the_same_files_again_changes_nothing(db, imported):
    before = (await db.scalars(select(City.updated_at).order_by(City.id))).all()

    result = await import_catalog()
    assert result.changed is False
    assert result.catalog_version == 1
    db.expire_all()
    assert await catalog_version(db) == 1
    assert set((await versions(db)).values()) == {1}
    # Not even an UPDATE that rewrites the same values (updated_at unchanged).
    assert (await db.scalars(select(City.updated_at).order_by(City.id))).all() == before


async def test_an_edit_bumps_only_that_city(db, imported, frozen_clock):
    frozen_clock.set("2026-12-05T09:00:00Z")
    result = await import_catalog(rename_place(real_content(), "rome", "rome-trevi", "Fontana di Trevi"))

    assert result.updated_cities == ["rome"]
    assert result.catalog_version == 2
    current = await versions(db)
    assert current["rome"] == 2
    for city_id, version in current.items():
        if city_id != "rome":
            assert version == 1, city_id

    trevi = await db.get(Place, "rome-trevi")
    assert trevi.name == "Fontana di Trevi"
    assert trevi.updated_at.isoformat() == "2026-12-05T09:00:00+00:00"


async def test_moving_a_pin_recomputes_the_location(db, imported):
    city = find_city(real_content(), "lisbon")
    moved = []
    for place in city.places:
        if place.id == "belem-tower":
            moved.append(place.model_copy(update={"latitude": 38.6920}))
        else:
            moved.append(place)
    await import_catalog(replace_city(real_content(), city.model_copy(update={"places": moved})))

    y = await db.scalar(text("SELECT ST_Y(location::geometry) FROM places WHERE id = 'belem-tower'"))
    assert y == 38.6920


# ---------------------------------------------------------------- retiring


async def test_a_removed_place_is_retired_and_can_come_back(db, imported):
    result = await import_catalog(drop_place(real_content(), "paris", "paris-lecomptoir"))
    assert result.retired_places == ["paris-lecomptoir"]
    assert result.updated_cities == ["paris"]
    comptoir = await db.get(Place, "paris-lecomptoir")
    assert comptoir.status == CatalogStatus.RETIRED  # still there: trips may point at it

    result = await import_catalog()  # the original files again
    assert result.updated_cities == ["paris"]
    db.expire_all()
    assert (await db.get(Place, "paris-lecomptoir")).status == CatalogStatus.ACTIVE
    assert (await versions(db))["paris"] == 3  # each change is a new version, even going back


async def test_a_removed_city_is_retired_with_its_places(db, imported):
    result = await import_catalog(without_city(real_content(), "kyoto"))
    assert result.retired_cities == ["kyoto"]
    assert sorted(result.retired_places) == ["fushimi-inari", "nishiki-market", "railway-museum"]
    assert result.catalog_version == 2

    kyoto = await db.get(City, "kyoto")
    assert kyoto.status == CatalogStatus.RETIRED
    assert kyoto.content_version == 2  # phones holding Kyoto v1 learn it changed

    # Importing the same reduced files again: nothing more to do.
    assert (await import_catalog(without_city(real_content(), "kyoto"))).changed is False


async def test_a_place_can_move_to_another_city(db, imported):
    """An editor files the Picasso Museum under Rome by mistake, then fixes it."""
    content = real_content()
    barcelona = find_city(content, "barcelona")
    rome = find_city(content, "rome")
    picasso = None
    stay = []
    for place in barcelona.places:
        if place.id == "barcelona-picasso":
            picasso = place
        else:
            stay.append(place)
    # Same coordinates would fail the 50 km rule; this is the database's view
    # only, so build the Content directly (the files would refuse it).
    moved_picasso = picasso.model_copy(update={"latitude": 41.9, "longitude": 12.49})
    content = replace_city(content, barcelona.model_copy(update={"places": stay}))
    content = replace_city(content, rome.model_copy(update={"places": list(rome.places) + [moved_picasso]}))

    result = await import_catalog(content)
    assert sorted(result.updated_cities) == ["barcelona", "rome"]
    picasso_row = await db.get(Place, "barcelona-picasso")
    assert picasso_row.city_id == "rome"
    assert picasso_row.status == CatalogStatus.ACTIVE


# ---------------------------------------------------------------- two at once


async def test_two_imports_at_the_same_time_make_one_version():
    """
    Two servers start after a deploy and both import. The advisory lock lets
    one go first; the other waits, then sees "same hash" and does nothing.
    Without the lock, both would write catalog version 1 -> 2 -> ... or fail
    on the primary key of a new city.
    """
    await warm_up_pool(4)
    results = await asyncio.gather(import_catalog(), import_catalog())

    changed = []
    for result in results:
        changed.append(result.changed)
    assert sorted(changed) == [False, True]
    for result in results:
        assert result.catalog_version == 1
