"""
The public catalog's response shapes.

THE SAME FIELDS THE APPS' FAKE SERVICES RETURN TODAY, PLUS A FEW
    Android CityDto:  id, name, country, description, imageUrl, travelTips
    iOS CityDTO:      the same (with `imageURL`: its decoder maps the key in 7A)
    Android PlaceDto: id, cityId, name, description, category, imageUrl, rating
    iOS PlaceDTO:     the same

New fields (both apps ignore unknown JSON keys, so nothing breaks):
    latitude, longitude   where it is (Phase 2: "near me", distances, Maps)
    timeZone              the city's clock (Phase 5: trip days)
    placeCount            "12 places" on the city card, without loading them
    version               the city's content_version: "has Lisbon changed
                          since I downloaded it?" (Phase 6's packs use it)
    updatedAt             when this row last changed (ISO-8601 UTC)

Coordinates are plain decimal degrees, the numbers Android's `LatLng` and
iOS's `CLLocationCoordinate2D` take: no GeoJSON, nothing to decode.
"""

from pydantic import Field

from app.models.enums import PlaceCategory
from app.schemas.common import CamelModel, UtcDateTime


class CityResponse(CamelModel):
    id: str = Field(examples=["lisbon"])
    name: str = Field(examples=["Lisbon"])
    country: str = Field(examples=["Portugal"])
    description: str
    image_url: str
    travel_tips: list[str]
    latitude: float = Field(examples=[38.7223])
    longitude: float = Field(examples=[-9.1393])
    time_zone: str = Field(examples=["Europe/Lisbon"])
    place_count: int = Field(description="How many places the city has (listed ones only).")
    version: int = Field(description="Goes up by one whenever this city or one of its places changes.")
    updated_at: UtcDateTime


class PlaceResponse(CamelModel):
    id: str = Field(examples=["belem-tower"])
    city_id: str = Field(examples=["lisbon"])
    name: str = Field(examples=["Belém Tower"])
    description: str
    category: PlaceCategory
    image_url: str
    rating: float = Field(examples=[4.6], description="0.0 to 5.0")
    latitude: float = Field(examples=[38.6916])
    longitude: float = Field(examples=[-9.2160])
    # Phase 7: places imported from OpenStreetMap must credit it (ODbL).
    # The apps show this line under the place; null for the team's own places.
    attribution: str | None = Field(default=None, examples=["© OpenStreetMap contributors"])
    updated_at: UtcDateTime
