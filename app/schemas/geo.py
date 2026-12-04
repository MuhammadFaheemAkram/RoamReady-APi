"""
Phase 2's response shapes: places near a point, "which city am I in?", and search.

DISTANCES ARE METRES, ALWAYS, as whole numbers (`distanceM: 850`). The
apps format them in the traveller's unit (settings.distanceUnit): "850 m",
"0.5 mi", "12 km". The server never sends "850 m" as text: formatting is
the phone's job (its language, its unit), like dates.
"""

from enum import StrEnum

from pydantic import Field

from app.schemas.catalog import CityResponse, PlaceResponse
from app.schemas.common import CamelModel


class NearbyPlace(PlaceResponse):
    """A place, plus how far it is and which city it's in (a nearby search can cross a city's edge)."""

    city_name: str = Field(examples=["Lisbon"])
    distance_m: int = Field(examples=[850], description="Metres from the point you sent, on the real Earth.")


class LocateMatch(StrEnum):
    """How sure "you are in Lisbon" is."""

    INSIDE = "INSIDE"  # the point is inside the city's bounds box
    NEARBY = "NEARBY"  # outside every box, but within 50 km of a city centre (the airport, a day trip)
    NONE = "NONE"  # no city of the catalog around here


class LocateResponse(CamelModel):
    """
    GET /cities/locate. Always 200: "no city here" is a normal answer for a
    traveller between cities, not an error (match = NONE, city = null).
    """

    match: LocateMatch
    city: CityResponse | None
    distance_m: int | None = Field(description="Metres to the city CENTRE; null when match = NONE.")


class CitySearchHit(CityResponse):
    score: float = Field(description="0 to about 1.25: how well the name matched, plus a bonus for being near you.")


class PlaceSearchHit(PlaceResponse):
    city_name: str
    score: float
    distance_m: int | None = Field(description="Only when you sent lat/lng.")


class SearchResponse(CamelModel):
    query: str = Field(description="The query as searched: trimmed, spaces collapsed.")
    cities: list[CitySearchHit]
    places: list[PlaceSearchHit]
