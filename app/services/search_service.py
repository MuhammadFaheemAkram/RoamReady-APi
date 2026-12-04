"""
SearchService: one search box for cities AND places (Phase 2).

    GET /search?q=colloseum                 -> Colosseum (a typo still finds it)
    GET /search?q=guell                     -> Park Güell (accents don't matter)
    GET /search?q=japan                     -> Kyoto, Tokyo (cities match by country too)
    GET /search?q=museum&lat=..&lng=..      -> the museums NEAR YOU first

HOW A TYPO STILL MATCHES: TRIGRAMS (the pg_trgm extension)
A trigram is 3 letters in a row. "eiffel" -> "  e", " ei", "eif", "iff",
"ffe", "fel", "el ". Two words that share most of their trigrams are
probably the same word misspelt: "eifel" shares 6 of its 7 with "eiffel".

    word_similarity('eifel', 'eiffel tower') = 0.63
        "how well does the query match the best PART of the name"
        (0 = nothing in common, 1 = the query appears as it is)

    'eifel' <% 'eiffel tower'
        true when word_similarity >= pg_trgm.word_similarity_threshold.
        THIS form can use the GIN trigram index; a WHERE on
        word_similarity(...) >= 0.5 could not (it'd score every row).

WHY 0.5 (the default threshold is 0.6): measured on the catalog's names
(PHASE_2_SUMMARY has the table). At 0.5 the typos people make still match
("colloseum" 0.54, "picaso" 0.71) while unrelated names stay out
("central park" vs "Park Güell" is 0.38). Set per transaction with
set_config(..., true), so it never leaks to other requests on the same
pooled connection.

ACCENTS AND CAPITALS: roam_fold(text) = lower(unaccent(text)), a function
the migration creates. Both sides go through it: "Park Güell" is indexed as
"park guell", and the query "GÜELL" becomes "guell". (Why a
wrapper function: app/models/catalog.py, ROAM_FOLD_SQL.)

NEAR ME FIRST: with lat/lng, each result gets a bonus that shrinks with distance

    score = similarity + 0.25 / (1 + km / 5)
              0 km: +0.25    5 km: +0.125    50 km: +0.02    across the world: ~0

so "museum" typed in Lisbon lists Lisbon's museums before the Louvre, while
a much better text match far away still wins over a poor one next door.
"""

from sqlalchemy import func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CatalogStatus, City, Place
from app.models.geo import make_point
from app.schemas.geo import CitySearchHit, PlaceSearchHit, SearchResponse
from app.services.catalog_service import place_count_column
from app.services.geo_service import rounded_metres

WORD_SIMILARITY_THRESHOLD = 0.5
NEAR_ME_MAX_BONUS = 0.25
NEAR_ME_HALF_BONUS_KM = 5


def normalize_query(raw: str) -> str:
    """'  eiffel   tower ' -> 'eiffel tower': what the user meant, and what the response echoes."""
    return " ".join(raw.split())


class SearchService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def search(
        self,
        query: str,
        latitude: float | None,
        longitude: float | None,
        limit: int,
    ) -> SearchResponse:
        # Transaction-local (the `true`): reset at COMMIT/ROLLBACK.
        await self.db.execute(
            select(func.set_config("pg_trgm.word_similarity_threshold", str(WORD_SIMILARITY_THRESHOLD), True))
        )
        folded_query = func.roam_fold(literal(query))

        point = None
        if latitude is not None and longitude is not None:
            point = make_point(latitude, longitude)

        cities = await self._search_cities(folded_query, point, limit)
        places = await self._search_places(folded_query, point, limit)
        return SearchResponse(query=query, cities=cities, places=places)

    async def _search_cities(self, folded_query, point, limit: int) -> list[CitySearchHit]:
        """Matches the name OR the country ("japan" finds Kyoto and Tokyo). The better of the two counts."""
        name_match = folded_query.op("<%")(func.roam_fold(City.name))
        country_match = folded_query.op("<%")(func.roam_fold(City.country))
        similarity = func.greatest(
            func.word_similarity(folded_query, func.roam_fold(City.name)),
            func.word_similarity(folded_query, func.roam_fold(City.country)),
        )
        if point is not None:
            distance = func.ST_Distance(City.location, point)
            score = (similarity + self._near_me_bonus(distance)).label("score")
        else:
            score = similarity.label("score")

        statement = (
            select(City, place_count_column(), score)
            .where(City.status == CatalogStatus.ACTIVE, name_match | country_match)
            .order_by(score.desc(), City.name, City.id)
            .limit(limit)
        )
        hits = []
        for city, place_count, city_score in (await self.db.execute(statement)).all():
            hits.append(
                CitySearchHit(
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
                    score=round(city_score, 3),
                )
            )
        return hits

    async def _search_places(self, folded_query, point, limit: int) -> list[PlaceSearchHit]:
        similarity = func.word_similarity(folded_query, func.roam_fold(Place.name))
        columns = [Place, City.name.label("city_name")]
        if point is not None:
            distance = func.ST_Distance(Place.location, point)
            score = (similarity + self._near_me_bonus(distance)).label("score")
            columns.append(score)
            columns.append(rounded_metres(distance).label("distance_m"))
        else:
            score = similarity.label("score")
            columns.append(score)

        statement = (
            select(*columns)
            .join(City, City.id == Place.city_id)
            .where(
                Place.status == CatalogStatus.ACTIVE,
                City.status == CatalogStatus.ACTIVE,
                # The indexed form: the GIN index on roam_fold(name) answers this.
                folded_query.op("<%")(func.roam_fold(Place.name)),
            )
            .order_by(score.desc(), Place.name, Place.id)
            .limit(limit)
        )
        hits = []
        for row in (await self.db.execute(statement)).all():
            place = row[0]
            distance_m = None
            if point is not None:
                distance_m = row.distance_m
            hits.append(
                PlaceSearchHit(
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
                    city_name=row.city_name,
                    score=round(row.score, 3),
                    distance_m=distance_m,
                )
            )
        return hits

    @staticmethod
    def _near_me_bonus(distance_metres):
        """0.25 / (1 + km / 5), in SQL (see the module docstring)."""
        kilometres = distance_metres / 1000.0
        return NEAR_ME_MAX_BONUS / (1 + kilometres / NEAR_ME_HALF_BONUS_KM)
