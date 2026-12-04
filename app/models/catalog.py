"""
THE CATALOG: cities and places. The same for every traveller, written by
the RoamReady team (content/cities/*.yaml), read by everyone.

    cities          one row per city: Lisbon, Kyoto, Paris, ...
    places          one row per place, each in ONE city: Belém Tower, ...
    catalog_state   ONE row: the catalog's version number (for ETags)

WHAT'S NEW COMPARED WITH THE APPS' FAKE DATA
  - real coordinates (latitude/longitude) on every city and place, plus a
    PostGIS `location` column computed from them (app/models/geo.py);
  - a time zone per city: from Phase 5, "Day 1 of your Tokyo trip" is a day
    in Tokyo, whatever the phone's clock says;
  - status ACTIVE / RETIRED instead of deleting (app/models/enums.py);
  - VERSIONS. Each city has a `content_version` that goes up only when that
    city or one of its places really changes. The whole catalog has one
    version too (catalog_state). They make cheap ETags (app/core/http_cache.py)
    and, in Phase 6, the offline city PACKS: "pack v7 of Lisbon".

IDS ARE THE APPS' OWN SLUGS ("lisbon", "belem-tower", "paris-eiffel"), so
places that a phone has already saved, or put in a trip, keep matching
after the apps switch to the server. (Why the catalog is merged at all:
README, "The catalog".)
"""

from datetime import datetime

from sqlalchemy import DDL, CheckConstraint, Computed, DateTime, Enum, Float, ForeignKey, Index, Integer, String, Text, event, func, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin
from app.models.enums import CatalogStatus, PlaceCategory, PlaceSource
from app.models.geo import BOX_FROM_BOUNDS, POINT_FROM_LAT_LNG, Geography

# ---------------------------------------------------------------------------
# SEARCH TEXT FOLDING (Phase 2): roam_fold('Belém Tower') = 'belem tower'.
#
# Travellers type without accents ("Belem", "Guell", "Sao Paulo"), so search
# compares FOLDED text: lower case, accents removed (the `unaccent`
# extension). To INDEX an expression, PostgreSQL requires every function in
# it to be IMMUTABLE (same input -> same output, forever). unaccent() is only
# STABLE: its result depends on which dictionary the search_path finds. So we
# wrap it in our own function that names the dictionary explicitly
# ('public.unaccent') and declare THAT immutable: the standard recipe.
#
# Defined HERE so both the migration and the tests' create_all use the same
# text (the event below runs it before the tables are created).
ROAM_FOLD_SQL = """
CREATE OR REPLACE FUNCTION roam_fold(value text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
AS $$ SELECT lower(public.unaccent('public.unaccent'::regdictionary, value)) $$
"""
event.listen(Base.metadata, "before_create", DDL(ROAM_FOLD_SQL))
event.listen(Base.metadata, "after_drop", DDL("DROP FUNCTION IF EXISTS roam_fold(text)"))

# The rules a coordinate must follow, written ONCE for both tables.
LATITUDE_RULE = "latitude BETWEEN -90 AND 90"
LONGITUDE_RULE = "longitude BETWEEN -180 AND 180"


class City(TimestampMixin, Base):
    __tablename__ = "cities"
    __table_args__ = (
        CheckConstraint(LATITUDE_RULE, name="latitude_range"),
        CheckConstraint(LONGITUDE_RULE, name="longitude_range"),
        CheckConstraint("content_version >= 1", name="content_version_positive"),
        # A GiST index: the spatial index. A normal B-tree sorts values on
        # ONE line (a < b < c) and can't answer "near this point"; GiST
        # stores nested bounding boxes and can (Phase 2 measures it).
        Index("ix_cities_location", "location", postgresql_using="gist"),
        # Phase 2: "which city am I in?" asks "which box covers this point?".
        Index("ix_cities_bounds", "bounds", postgresql_using="gist"),
        CheckConstraint("bounds_south < bounds_north AND bounds_west < bounds_east", name="bounds_order"),
    )

    id: Mapped[str] = mapped_column(String(60), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    country: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text)
    image_url: Mapped[str] = mapped_column(String(500))
    # TEXT[]: a PostgreSQL array. The tips are always read and written with
    # their city, in order, never searched alone: no table of their own needed.
    travel_tips: Mapped[list[str]] = mapped_column(ARRAY(Text))

    # IANA name ("Europe/Lisbon"): the city's own clock (Phase 5).
    time_zone: Mapped[str] = mapped_column(String(64))

    # The city centre (where a map of the city opens).
    latitude: Mapped[float] = mapped_column(Float)
    longitude: Mapped[float] = mapped_column(Float)
    # Computed BY POSTGRESQL from the two numbers above (STORED = saved on
    # disk like a normal column, so it can be indexed). We never write it.
    # deferred + raiseload: NOT loaded with the row (Python has no use for
    # the binary point), and touching it by mistake raises instead of running
    # a hidden query. It's only ever used INSIDE SQL (ST_DWithin, ...).
    location: Mapped[object] = mapped_column(
        Geography("Point"), Computed(POINT_FROM_LAT_LNG, persisted=True), deferred=True, deferred_raiseload=True
    )

    # Phase 2: the city's area as a box (content/cities/*.yaml, `bounds:`),
    # four plain numbers plus the polygon PostgreSQL computes from them (the
    # same "one source of truth" idea as `location`).
    bounds_south: Mapped[float] = mapped_column(Float)
    bounds_west: Mapped[float] = mapped_column(Float)
    bounds_north: Mapped[float] = mapped_column(Float)
    bounds_east: Mapped[float] = mapped_column(Float)
    bounds: Mapped[object] = mapped_column(
        Geography("Polygon"), Computed(BOX_FROM_BOUNDS, persisted=True), deferred=True, deferred_raiseload=True
    )

    status: Mapped[CatalogStatus] = mapped_column(
        Enum(CatalogStatus, name="catalog_status"), default=CatalogStatus.ACTIVE, server_default=CatalogStatus.ACTIVE.value
    )

    # SHA-256 of the city's content INCLUDING its places, in a fixed form
    # (app/services/catalog_import.py). The import compares hashes to know
    # whether anything really changed: same file again = nothing to do.
    content_hash: Mapped[str] = mapped_column(String(64))
    # 1, 2, 3, ...: goes up by one each time content_hash changes.
    content_version: Mapped[int] = mapped_column(Integer, default=1)

    # Phase 6: when an editor last changed this city (or one of its places)
    # through the admin API. NULL: the content file is in charge. Not NULL:
    # the DATABASE is, and the file import skips this city (unless --force),
    # so a deploy can't silently undo an editor's fix. (catalog_import.py)
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:
        return f"<City {self.id} v{self.content_version}>"


class Place(TimestampMixin, Base):
    __tablename__ = "places"
    __table_args__ = (
        CheckConstraint(LATITUDE_RULE, name="latitude_range"),
        CheckConstraint(LONGITUDE_RULE, name="longitude_range"),
        CheckConstraint("rating >= 0 AND rating <= 5", name="rating_range"),
        Index("ix_places_location", "location", postgresql_using="gist"),
        # "The places of Lisbon that are still listed", the most common question.
        Index("ix_places_city_id_status", "city_id", "status"),
        # Phase 2: fuzzy name search. A GIN index of the TRIGRAMS of the
        # folded name ("eiffel tower" -> "  e", " ei", "eif", "iff", ...):
        # PostgreSQL finds names sharing many trigrams with the query
        # without reading every row (measured in PHASE_2_SUMMARY).
        Index("ix_places_name_trgm", text("roam_fold(name) gin_trgm_ops"), postgresql_using="gin"),
        # Phase 7: one OpenStreetMap element is at most ONE catalog place.
        # Partial: most places have no osm_ref (NULL), and NULLs never clash anyway.
        Index("uq_places_osm_ref", "osm_ref", unique=True, postgresql_where=text("osm_ref IS NOT NULL")),
        CheckConstraint(r"osm_ref ~ '^(node|way|relation)/[0-9]+$'", name="osm_ref_format"),
    )

    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    # RESTRICT: a city with places can't be deleted by accident (cities are retired, never deleted).
    city_id: Mapped[str] = mapped_column(ForeignKey("cities.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text)
    category: Mapped[PlaceCategory] = mapped_column(Enum(PlaceCategory, name="place_category"))
    image_url: Mapped[str] = mapped_column(String(500))
    # 0.0 to 5.0, the curated rating the apps show as stars.
    rating: Mapped[float] = mapped_column(Float)

    latitude: Mapped[float] = mapped_column(Float)
    longitude: Mapped[float] = mapped_column(Float)
    location: Mapped[object] = mapped_column(
        Geography("Point"), Computed(POINT_FROM_LAT_LNG, persisted=True), deferred=True, deferred_raiseload=True
    )

    status: Mapped[CatalogStatus] = mapped_column(
        Enum(CatalogStatus, name="catalog_status"), default=CatalogStatus.ACTIVE, server_default=CatalogStatus.ACTIVE.value
    )
    # Phase 7: where the data came from, and the OpenStreetMap element it
    # is linked to ("way/24341353"), if any. An approved import is OSM with
    # a ref; a team place an editor MERGED with an OSM element keeps MANUAL
    # (its data is still ours) but gets the ref, so later imports know it.
    source: Mapped[PlaceSource] = mapped_column(
        Enum(PlaceSource, name="place_source"), default=PlaceSource.MANUAL, server_default=PlaceSource.MANUAL.value
    )
    osm_ref: Mapped[str | None] = mapped_column(String(40))

    def __repr__(self) -> str:
        return f"<Place {self.id} ({self.city_id})>"


class CatalogState(Base):
    """
    ONE row (id = 1, enforced by a CHECK): the version of the WHOLE catalog.

    It goes up when ANY city changes (a city's content_version only when
    THAT city changes). GET /cities uses it as its ETag: the list of cities
    is the same until some city changes.

    Why a row and not MAX(content_version)? Retiring a city or adding a new
    one at version 1 wouldn't raise the maximum, and the list would look
    "unchanged" to every phone.
    """

    __tablename__ = "catalog_state"
    __table_args__ = (CheckConstraint("id = 1", name="single_row"),)

    # autoincrement=False: always 1, so no SERIAL sequence behind it.
    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1, autoincrement=False)
    version: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
