"""
The PostGIS column type, and the ONE expression that turns latitude and
longitude into a point.

WHAT IS POSTGIS?
An extension that teaches PostgreSQL about places on Earth: new column
types (geometry, geography), hundreds of functions (ST_Distance,
ST_DWithin, ST_Contains, ...) and a spatial index (GiST) that makes "what is
near this point?" fast. It is installed INSIDE the database
(`CREATE EXTENSION postgis`), so Python needs no extra package: we just
call its SQL functions through SQLAlchemy's `func`.

GEOMETRY vs GEOGRAPHY
  geometry   points on a FLAT plane. Distances come out in the units of the
             coordinates, here DEGREES. One degree of longitude is 111 km at
             the equator and 0 km at the pole, so "within 0.01 degrees" is a
             different distance in Lisbon and in Oslo. Wrong for us.
  geography  points on the real, ROUND Earth (the WGS 84 ellipsoid, the one
             GPS uses). Distances are in METRES, correct anywhere.
We store geography. (Most maths is a little slower on geography, but our
questions are all "how many metres?", which is exactly what it answers.)

SRID 4326
A "spatial reference id": which coordinate system the numbers are in.
4326 = WGS 84 latitude/longitude, the numbers a phone's GPS gives you.

LONGITUDE FIRST!
ST_MakePoint(x, y) takes x = LONGITUDE, y = latitude. People say "lat,
lng"; maths says "x, y". Swapping them is the classic PostGIS bug: Lisbon
(38.72, -9.14) becomes a point in Antarctica's sea (-9.14, 38.72). The
content check (app/domain/content.py) catches it: every place must be
within 50 km of its city.

ONE SOURCE OF TRUTH: latitude/longitude are plain DOUBLE columns (easy to
read, easy to send to the apps), and the geography column is COMPUTED by
PostgreSQL from them (a STORED generated column). Nobody can update one and
forget the other.

Android analogy: the plain numbers are what you'd put in a `LatLng`; the
geography column is like a spatial index the database keeps for you.
"""

from sqlalchemy import cast, func
from sqlalchemy.types import UserDefinedType

# WGS 84, the GPS coordinate system.
WGS84 = 4326


class Geography(UserDefinedType):
    """
    `geography(Point, 4326)` as a SQLAlchemy column type.

    We never READ this column into Python (the apps get latitude and
    longitude from the plain columns); we only use it inside SQL functions.
    So the type needs no conversion code, only its name in CREATE TABLE.
    """

    cache_ok = True

    def __init__(self, shape: str = "Point", srid: int | str = WGS84):
        # Reflection (alembic check) reads "geography(Point,4326)" back from
        # the database and calls Geography("Point", "4326"): hence the srid.
        self.shape = shape
        self.srid = int(srid)

    def get_col_spec(self, **kw) -> str:
        return f"geography({self.shape}, {self.srid})"


# The generated-column expression: (longitude, latitude) -> a geography point.
# ST_SetSRID says "these numbers are WGS 84"; ::geography switches to round-Earth maths.
POINT_FROM_LAT_LNG = f"ST_SetSRID(ST_MakePoint(longitude, latitude), {WGS84})::geography"

# Phase 2: a city's BOUNDS box -> a geography polygon. ST_MakeEnvelope takes
# (xmin = west, ymin = south, xmax = east, ymax = north): longitude first again.
# On geography the box's edges are great-circle arcs, not lines of latitude,
# so its top and bottom bulge a little toward the pole (a few metres for a
# 20 km city): irrelevant for "am I in Lisbon?".
BOX_FROM_BOUNDS = f"ST_MakeEnvelope(bounds_west, bounds_south, bounds_east, bounds_north, {WGS84})::geography"


def make_point(latitude: float, longitude: float):
    """
    The SQL expression for a point the APP sent (Phase 2: ?lat=&lng=), the
    same construction as the stored columns, so they compare correctly:

        CAST(ST_SetSRID(ST_MakePoint(:lng, :lat), 4326) AS geography(Point, 4326))

    The numbers travel as bound PARAMETERS, never pasted into the SQL text.
    """
    return cast(func.ST_SetSRID(func.ST_MakePoint(longitude, latitude), WGS84), Geography("Point"))
