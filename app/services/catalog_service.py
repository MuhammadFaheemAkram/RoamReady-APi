"""
CatalogService: reading the public catalog (cities and places).

Every method answers in AS FEW QUERIES AS POSSIBLE, and the "has it
changed?" part comes FIRST, so a 304 costs one small query:

    list_cities()         1 query: the catalog version          (+1 for the list, only on a 200)
    get_city(id)          1 query: the city with its place count
    list_places(id, cat)  1 query: the city's version          (+1 for the places, only on a 200)
    get_place(id)         1 query: the place with its city's version

NO IN-MEMORY CACHE (DevJourney had one; this is on purpose)
DevJourney's catalog was one big tree (5 roadmaps, 67 topics, resources,
challenges) built from 5 tables, so it kept the JSON in memory per release.
Here every answer is ONE indexed query over a few dozen rows: well under a
millisecond in PostgreSQL. A cache would add a way to serve stale data and
save nothing measurable. The repeat requests are handled by HTTP caching
instead (304s, max-age), and in Phase 6 by static city packs behind nginx.
Rule: measure first, cache only what is expensive.

RETIRED = NOT FOUND (404). A retired city or place is gone from the
catalog. (Phase 3's saved places and trips keep their own copy of it.)
"""

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError
from app.domain.osm import OSM_ATTRIBUTION
from app.models import CatalogState, CatalogStatus, City, Place, PlaceCategory, PlaceSource
from app.schemas import CityResponse, PlaceResponse

CITY_NOT_FOUND = "City not found."
PLACE_NOT_FOUND = "Place not found."


@dataclass
class CityVersion:
    """The two facts the 304 check needs about a city."""

    id: str
    version: int


def to_city_response(city: City, place_count: int) -> CityResponse:
    return CityResponse(
        id=city.id,
        name=city.name,
        country=city.country,
        description=city.description,
        image_url=city.image_url,
        travel_tips=city.travel_tips,
        latitude=city.latitude,
        longitude=city.longitude,
        time_zone=city.time_zone,
        place_count=place_count,
        version=city.content_version,
        updated_at=city.updated_at,
    )


def to_place_response(place: Place) -> PlaceResponse:
    return PlaceResponse(
        id=place.id,
        city_id=place.city_id,
        name=place.name,
        description=place.description,
        category=place.category,
        image_url=place.image_url,
        rating=place.rating,
        latitude=place.latitude,
        longitude=place.longitude,
        attribution=OSM_ATTRIBUTION if place.source == PlaceSource.OSM else None,
        updated_at=place.updated_at,
    )


def place_count_column():
    """
    A CORRELATED SUBQUERY: for each city row, count its active places.

        SELECT cities.*, (SELECT count(*) FROM places
                          WHERE places.city_id = cities.id AND places.status = 'ACTIVE')
        FROM cities ...

    One query for the whole list, instead of one extra query per city (the
    "N+1" problem). The (city_id, status) index makes each count an index scan.
    """
    return (
        select(func.count(Place.id))
        .where(Place.city_id == City.id, Place.status == CatalogStatus.ACTIVE)
        .correlate(City)
        .scalar_subquery()
    )


class CatalogService:
    def __init__(self, db: AsyncSession):
        self.db = db

    # ------------------------------------------------------------- cities

    async def catalog_version(self) -> int:
        """0 on a fresh server (nothing imported yet): an empty list, still cacheable."""
        version = await self.db.scalar(select(CatalogState.version).where(CatalogState.id == 1))
        if version is None:
            return 0
        return version

    async def list_cities(self) -> list[CityResponse]:
        """Every active city, A to Z, each with its place count (ONE query)."""
        statement = (
            select(City, place_count_column())
            .where(City.status == CatalogStatus.ACTIVE)
            .order_by(City.name, City.id)
        )
        responses = []
        for city, place_count in (await self.db.execute(statement)).all():
            responses.append(to_city_response(city, place_count))
        return responses

    async def get_city(self, city_id: str) -> CityResponse:
        statement = select(City, place_count_column()).where(City.id == city_id, City.status == CatalogStatus.ACTIVE)
        row = (await self.db.execute(statement)).first()
        if row is None:
            raise NotFoundError(CITY_NOT_FOUND)
        city, place_count = row
        return to_city_response(city, place_count)

    # ------------------------------------------------------------- places

    async def city_version(self, city_id: str) -> CityVersion:
        """Only the version: what a 304 check needs. 404 for an unknown or retired city."""
        statement = select(City.id, City.content_version).where(City.id == city_id, City.status == CatalogStatus.ACTIVE)
        row = (await self.db.execute(statement)).first()
        if row is None:
            raise NotFoundError(CITY_NOT_FOUND)
        return CityVersion(id=row.id, version=row.content_version)

    async def list_places(self, city_id: str, category: PlaceCategory | None) -> list[PlaceResponse]:
        """
        The city's active places, best rated first (ties: A to Z, then id,
        so the order is stable: the same request always gives the same bytes,
        which a strong ETag promises).
        """
        statement = select(Place).where(Place.city_id == city_id, Place.status == CatalogStatus.ACTIVE)
        if category is not None:
            statement = statement.where(Place.category == category)
        statement = statement.order_by(Place.rating.desc(), Place.name, Place.id)

        responses = []
        for place in (await self.db.scalars(statement)).all():
            responses.append(to_place_response(place))
        return responses

    async def get_place(self, place_id: str) -> tuple[PlaceResponse, int]:
        """The place and its city's version (for the ETag), in one query (a JOIN)."""
        statement = (
            select(Place, City.content_version)
            .join(City, City.id == Place.city_id)
            .where(
                Place.id == place_id,
                Place.status == CatalogStatus.ACTIVE,
                City.status == CatalogStatus.ACTIVE,
            )
        )
        row = (await self.db.execute(statement)).first()
        if row is None:
            raise NotFoundError(PLACE_NOT_FOUND)
        place, city_version = row
        return to_place_response(place), city_version
