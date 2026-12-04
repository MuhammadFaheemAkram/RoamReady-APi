"""
GeoService: questions about WHERE (Phase 2).

    nearby(lat, lng, radius, category, limit)   "museums within 2 km of me"
    locate(lat, lng)                             "which city am I in?"

THE TWO SPATIAL QUESTIONS, AND THE ONE QUERY SHAPE EACH NEEDS

1. "Everything within R metres" -> ST_DWithin(location, point, R)
       SELECT ..., ST_Distance(location, point) AS distance
       FROM places
       WHERE ST_DWithin(location, point, 2000)          <- uses the GiST index
       ORDER BY distance
   ST_DWithin is the function to use, NOT `ST_Distance(...) < 2000`. Both
   give the same rows, but only ST_DWithin can use the index: PostGIS first
   asks the index for the rows whose BOUNDING BOX is near the point (fast,
   approximate), then checks the exact distance only for those few. A
   condition on ST_Distance must compute the distance for EVERY row
   (PHASE_2_SUMMARY measures both on a million places).

2. "Which polygon covers this point?" -> ST_Covers(bounds, point)
   Again index-assisted: the GiST index on `bounds` finds the boxes that
   might contain the point, and the exact test runs on those.
   (ST_Covers rather than ST_Contains: a point exactly ON the edge counts as
   inside. And ST_Contains doesn't exist for geography.)

THE POINT THE APP SENDS travels as two bound parameters and becomes a
geography in SQL (app/models/geo.py: make_point). Never format coordinates
into the SQL text: that's SQL injection, even with "just numbers".
"""

from sqlalchemy import Float, Integer, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CatalogStatus, City, Place, PlaceCategory
from app.models.geo import make_point
from app.schemas.geo import LocateMatch, LocateResponse, NearbyPlace
from app.services.catalog_service import place_count_column, to_city_response

# "You're near Lisbon" up to this far from its centre, when you're outside every box.
NEARBY_CITY_RADIUS_M = 50_000


def rounded_metres(distance_expression):
    """ST_Distance returns a float (metres, with millimetres). The apps need whole metres."""
    return cast(func.round(cast(distance_expression, Float)), Integer)


class GeoService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def nearby(
        self,
        latitude: float,
        longitude: float,
        radius_m: int,
        category: PlaceCategory | None,
        limit: int,
    ) -> list[NearbyPlace]:
        """Active places within radius_m of the point, nearest first (ties: by id, so the order is stable)."""
        point = make_point(latitude, longitude)
        distance = rounded_metres(func.ST_Distance(Place.location, point)).label("distance_m")

        statement = (
            select(Place, City.name.label("city_name"), distance)
            .join(City, City.id == Place.city_id)
            .where(
                Place.status == CatalogStatus.ACTIVE,
                func.ST_DWithin(Place.location, point, radius_m),
            )
        )
        if category is not None:
            statement = statement.where(Place.category == category)
        statement = statement.order_by(distance, Place.id).limit(limit)

        results = []
        for place, city_name, distance_m in (await self.db.execute(statement)).all():
            results.append(
                NearbyPlace(
                    id=place.id,
                    city_id=place.city_id,
                    name=place.name,
                    description=place.description,
                    category=place.category,
                    image_url=place.image_url,
                    rating=place.rating,
                    latitude=place.latitude,
                    longitude=place.longitude,
                    updated_at=place.updated_at,
                    city_name=city_name,
                    distance_m=distance_m,
                )
            )
        return results

    async def locate(self, latitude: float, longitude: float) -> LocateResponse:
        """
        ONE query does both steps:

            WHERE  inside the city's box  OR  within 50 km of its centre
            ORDER BY inside first, then the nearest centre
            LIMIT 1

        "Inside first": standing in Lisbon near its edge, you might be closer
        to some other city's CENTRE, but you're IN Lisbon. Two boxes that
        overlap (neighbouring cities) are settled by the nearer centre.
        """
        point = make_point(latitude, longitude)
        inside = func.ST_Covers(City.bounds, point).label("inside")
        distance = rounded_metres(func.ST_Distance(City.location, point)).label("distance_m")

        statement = (
            select(City, place_count_column(), inside, distance)
            .where(
                City.status == CatalogStatus.ACTIVE,
                or_(func.ST_Covers(City.bounds, point), func.ST_DWithin(City.location, point, NEARBY_CITY_RADIUS_M)),
            )
            .order_by(inside.desc(), distance, City.id)
            .limit(1)
        )
        row = (await self.db.execute(statement)).first()
        if row is None:
            return LocateResponse(match=LocateMatch.NONE, city=None, distance_m=None)

        city, place_count, is_inside, distance_m = row
        if is_inside:
            match = LocateMatch.INSIDE
        else:
            match = LocateMatch.NEARBY
        return LocateResponse(match=match, city=to_city_response(city, place_count), distance_m=distance_m)
