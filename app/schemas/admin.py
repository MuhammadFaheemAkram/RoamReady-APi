"""
Phase 6: the admin catalog's shapes (editors change cities and places).

EDITS USE OPTIMISTIC CONCURRENCY: If-Match
Two editors open Lisbon. Both change the description, both save: without a
check, the second silently erases the first. So:

    GET   /admin/cities/lisbon            200 + ETag: "a-3f9c0a1b2c3d4e5f"
    PATCH /admin/cities/lisbon            If-Match: "a-3f9c0a1b2c3d4e5f"
          -> 200 + the new ETag           (nobody changed it in between)
          -> 412 PRECONDITION_FAILED      (someone did: reload, then redo)
          -> 428 PRECONDITION_REQUIRED    (no If-Match at all: refused)

The ETag is a HASH OF THE RECORD'S EDITABLE FIELDS: a change to a field
(by anyone, through any path) changes it, and nothing else does. A place
edit doesn't invalidate the CITY's ETag, so two editors fixing two
different places of Lisbon never block each other.

PATCH bodies: send only what changes. Never null (like /settings): leave a
field out to keep it.
"""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, StringConstraints, field_validator

from app.domain.content import Description, HttpsUrl, Name, PlaceSlug, Tip
from app.models.enums import AuditAction, CatalogStatus, PlaceCategory, PlaceSource
from app.schemas.common import CamelModel, ClientFloat, NotABoolean, UtcDateTime

CityName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=100)]
Latitude = Annotated[float, Field(ge=-90, le=90), NotABoolean]
Longitude = Annotated[float, Field(ge=-180, le=180), NotABoolean]


class Bounds(CamelModel):
    south: Latitude
    west: Longitude
    north: Latitude
    east: Longitude


class PackInfo(CamelModel):
    version: int
    sha256: str
    gzip_bytes: int
    built_at: UtcDateTime


class CityAdmin(CamelModel):
    id: str
    name: str
    country: str
    description: str
    image_url: str
    travel_tips: list[str]
    time_zone: str
    latitude: float
    longitude: float
    bounds: Bounds
    status: CatalogStatus
    version: int
    place_count: int = Field(description="Active places.")
    edited_at: datetime | None = Field(
        description="Last change through this API. Set: the content file no longer overwrites this city on import."
    )
    pack: PackInfo | None = Field(description="The newest built pack (it may be one version behind for a minute).")


class CityUpdate(CamelModel):
    model_config = ConfigDict(extra="forbid")

    name: CityName = None
    country: CityName = None
    description: Description = None
    image_url: HttpsUrl = None
    travel_tips: list[Tip] = Field(default=None, min_length=1, max_length=10)
    time_zone: str = None
    latitude: Latitude = None
    longitude: Longitude = None
    bounds: Bounds = None

    @field_validator("*", mode="before")
    @classmethod
    def not_null_when_sent(cls, value):
        if value is None:
            raise ValueError("can't be null; leave the field out to keep its value")
        return value


class PlaceAdmin(CamelModel):
    id: str
    city_id: str
    name: str
    description: str
    category: PlaceCategory
    image_url: str
    rating: float
    latitude: float
    longitude: float
    status: CatalogStatus
    source: PlaceSource  # Phase 7
    osm_ref: str | None = Field(default=None, examples=["way/24341353"])  # Phase 7: the linked OSM element
    updated_at: UtcDateTime


class PlaceCreate(CamelModel):
    model_config = ConfigDict(extra="forbid")

    id: PlaceSlug = Field(description="Global and permanent: trips point at it. Lower-case words with hyphens.")
    name: Name
    description: Description
    category: PlaceCategory
    image_url: HttpsUrl
    rating: ClientFloat = Field(ge=0, le=5)
    latitude: Latitude
    longitude: Longitude


class PlaceUpdate(CamelModel):
    model_config = ConfigDict(extra="forbid")

    name: Name = None
    description: Description = None
    category: PlaceCategory = None
    image_url: HttpsUrl = None
    rating: ClientFloat = Field(default=None, ge=0, le=5)
    latitude: Latitude = None
    longitude: Longitude = None
    status: Literal["ACTIVE", "RETIRED"] = Field(
        default=None, description="RETIRED hides it from the catalog and packs (trips keep their snapshot)."
    )

    @field_validator("*", mode="before")
    @classmethod
    def not_null_when_sent(cls, value):
        if value is None:
            raise ValueError("can't be null; leave the field out to keep its value")
        return value


class AuditActor(CamelModel):
    id: str | None
    name: str


class AuditEntry(CamelModel):
    id: int
    action: AuditAction
    city_id: str
    place_id: str | None
    actor: AuditActor = Field(description='Who. A deleted account reads "A former editor".')
    changes: dict = Field(description='Only what changed: {"name": {"from": "…", "to": "…"}}.')
    city_version: int = Field(description="The city's version after this change.")
    created_at: UtcDateTime


class AuditPage(CamelModel):
    items: list[AuditEntry]
    next_before: int | None = Field(description="Pass as ?before= for older entries; null at the end.")
