"""
PROPERTY-BASED TESTS (Hypothesis) for the geography.

An example test checks ONE case you thought of: "from Rossio, Time Out
Market is 961 m away". A property test states a RULE and lets Hypothesis
invent hundreds of cases, including the awkward ones you didn't think of
(the poles, the 180th meridian, a radius of 1 m, a point exactly on an
edge). When a rule breaks, Hypothesis SHRINKS the case to the simplest one
that still fails, and saves it in .hypothesis/ to try again first next run.

The rules here compare PostGIS with plain Python written independently
(app/domain/geo.py: haversine). Two implementations that agree on hundreds
of random inputs are much stronger evidence than either one alone.

Android analogy: like a fuzz test, but with a precise rule to check and a
shrunk, readable failing case instead of a random crash.
"""

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select

from app.domain.geo import haversine_m
from app.models.geo import make_point
from app.schemas.geo import LocateMatch
from app.services.geo_service import GeoService
from tests.conftest import real_content

# The `db` and `imported` fixtures run once per TEST, not once per generated
# example. That's what we want here (the catalog never changes during these
# tests), so the health check that warns about it is switched off.
DB_PROPERTY = settings(
    max_examples=150,
    deadline=None,  # a database round trip takes a few ms: no time limit per example
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

# The Earth isn't a sphere: it's about 0.3 % flatter at the poles. PostGIS
# measures on the real ellipsoid (WGS 84); haversine on a sphere of the mean
# radius. The two disagree by up to about half a percent, depending on where
# and in which direction you measure.
SPHERE_TOLERANCE = 0.006

latitudes = st.floats(min_value=-90, max_value=90, allow_nan=False)
longitudes = st.floats(min_value=-180, max_value=180, allow_nan=False)

CITIES = real_content().cities
ALL_PLACES = []
for _city in CITIES:
    for _place in _city.places:
        ALL_PLACES.append(_place)


def close_enough(postgis_m: float, sphere_m: float) -> bool:
    return abs(postgis_m - sphere_m) <= sphere_m * SPHERE_TOLERANCE + 1


@DB_PROPERTY
@given(lat1=latitudes, lng1=longitudes, lat2=latitudes, lng2=longitudes)
async def test_postgis_distance_agrees_with_haversine(db, lat1, lng1, lat2, lng2):
    statement = select(func.ST_Distance(make_point(lat1, lng1), make_point(lat2, lng2)))
    postgis_m = await db.scalar(statement)
    assert close_enough(postgis_m, haversine_m(lat1, lng1, lat2, lng2))


@st.composite
def points_around_a_city(draw):
    """A city, then a point within about 30 km of its centre (where places are)."""
    city = draw(st.sampled_from(CITIES))
    latitude = city.latitude + draw(st.floats(min_value=-0.3, max_value=0.3))
    longitude = city.longitude + draw(st.floats(min_value=-0.3, max_value=0.3))
    return latitude, longitude


@DB_PROPERTY
@given(point=points_around_a_city(), radius_m=st.integers(min_value=1, max_value=30_000))
async def test_nearby_finds_exactly_the_places_within_the_radius(db, imported, point, radius_m):
    latitude, longitude = point
    results = await GeoService(db).nearby(latitude, longitude, radius_m, None, 50)

    found = set()
    for place in results:
        found.add(place.id)

    # The same question, answered by brute force in Python: measure every place.
    must_find = set()
    borderline = set()
    for place in ALL_PLACES:
        distance = haversine_m(latitude, longitude, place.latitude, place.longitude)
        if abs(distance - radius_m) <= distance * SPHERE_TOLERANCE + 1:
            # So close to the edge of the circle that the sphere and the
            # ellipsoid may disagree: either answer is right.
            borderline.add(place.id)
        elif distance < radius_m:
            must_find.add(place.id)

    assert must_find <= found
    assert found <= must_find | borderline

    # Nearest first.
    distances = []
    for place in results:
        distances.append(place.distance_m)
    assert distances == sorted(distances)


# How far inside the box a point must be to be tested. The box's edges in
# PostGIS are GEODESICS (the shortest path on the globe), not lines of
# constant latitude: between Lisbon's corners the south edge bows up to ~3 m
# north. A point 1 m inside the drawn edge can be outside the PostGIS box.
# 0.001 degrees (~100 m) keeps the test clear of that sliver.
EDGE_MARGIN_DEGREES = 0.001


@st.composite
def points_inside_a_city(draw):
    city = draw(st.sampled_from(CITIES))
    bounds = city.bounds
    latitude = draw(
        st.floats(min_value=bounds.south + EDGE_MARGIN_DEGREES, max_value=bounds.north - EDGE_MARGIN_DEGREES)
    )
    longitude = draw(st.floats(min_value=bounds.west + EDGE_MARGIN_DEGREES, max_value=bounds.east - EDGE_MARGIN_DEGREES))
    return city, latitude, longitude


@DB_PROPERTY
@given(case=points_inside_a_city())
async def test_any_point_inside_a_city_box_locates_that_city(db, imported, case):
    city, latitude, longitude = case
    answer = await GeoService(db).locate(latitude, longitude)
    assert answer.match == LocateMatch.INSIDE
    assert answer.city.id == city.id
    expected = haversine_m(latitude, longitude, city.latitude, city.longitude)
    assert close_enough(answer.distance_m, expected)


@DB_PROPERTY
@given(latitude=latitudes, longitude=longitudes)
async def test_locate_matches_a_brute_force_check_anywhere_on_earth(db, imported, latitude, longitude):
    """Anywhere at all: INSIDE only within some box, NEARBY only within 50 km, else NONE."""
    answer = await GeoService(db).locate(latitude, longitude)

    nearest_km = None
    for city in CITIES:
        distance = haversine_m(latitude, longitude, city.latitude, city.longitude)
        if nearest_km is None or distance < nearest_km:
            nearest_km = distance

    if answer.match == LocateMatch.NONE:
        # No city within 50 km (allowing for the sphere), so no box either:
        # every box lies within ~25 km of its centre.
        assert nearest_km > 50_000 * (1 - SPHERE_TOLERANCE)
    elif answer.match == LocateMatch.NEARBY:
        assert answer.city is not None
        assert answer.distance_m <= 50_000
    else:
        city = None
        for candidate in CITIES:
            if candidate.id == answer.city.id:
                city = candidate
        # Inside PostGIS's box -> inside (or within a few metres of) the drawn box.
        slack = EDGE_MARGIN_DEGREES
        assert city.bounds.south - slack <= latitude <= city.bounds.north + slack
        assert city.bounds.west - slack <= longitude <= city.bounds.east + slack
