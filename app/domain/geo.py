"""
Distance on the Earth, in plain Python (no database).

PostGIS does this inside the database (ST_Distance on geography). We ALSO
need it in Python, for checking the content files BEFORE they reach the
database ("is this place really within 50 km of its city?"), and later as
the reference that Phase 2's property tests compare PostGIS with.

THE HAVERSINE FORMULA
The shortest path between two points on a SPHERE (a "great circle").
The Earth is not quite a sphere (it's 21 km wider at the equator than pole
to pole), so haversine is off by up to ~0.5 % compared with PostGIS's
ellipsoid maths. For "is it within 50 km?" that's perfect; for "how many
metres to the next stop?" we let PostGIS answer.

Kotlin analogy: Android's `Location.distanceBetween()` does the same job
(on the ellipsoid, like PostGIS).
"""

import math

# The mean radius of the Earth, in metres (the IUGG value).
EARTH_RADIUS_M = 6_371_008.8


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Metres between two (latitude, longitude) points, in degrees."""
    # The formula works in radians, not degrees.
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lng2 - lng1)

    # a = how far apart the points are, as a number from 0 (same point) to 1 (opposite sides of the Earth).
    a = math.sin(delta_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    # min(1, ...): rounding can push `a` a hair above 1 for opposite points, and sqrt(1 - a) would fail.
    a = min(1.0, a)
    central_angle = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return EARTH_RADIUS_M * central_angle
