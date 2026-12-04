"""
Phase 7: the shapes of OpenStreetMap import runs and the moderation queue.

    POST /admin/imports                     {cityId} -> 202, a run (ADMIN)
    GET  /admin/imports?cityId=             runs, newest first
    GET  /admin/imports/{id}                one run: status, stats, error
    GET  /admin/candidates?cityId=&status=  the queue, newest first (keyset paging)
    GET  /admin/candidates/{id}
    POST /admin/candidates/{id}/approve     -> a new catalog place
    POST /admin/candidates/{id}/reject
    POST /admin/candidates/{id}/merge       -> "it's this place we already have"

OpenStreetMap gives a name, a category and a position. It doesn't give
what a travel guide needs: a description, a photo, a rating. So APPROVING
asks the editor for those three: a candidate is a lead, the editor writes
the entry.
"""

from typing import Annotated

from pydantic import ConfigDict, Field, StringConstraints

from app.domain.content import Description, HttpsUrl, Name, PlaceSlug
from app.models.enums import CandidateStatus, CatalogStatus, ImportStatus, PlaceCategory
from app.schemas.admin import AuditActor, PlaceAdmin
from app.schemas.common import CamelModel, ClientBool, ClientFloat, UtcDateTime

Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class ImportRequest(CamelModel):
    model_config = ConfigDict(extra="forbid")

    city_id: str = Field(examples=["lisbon"])


class ImportRunOut(CamelModel):
    id: int
    city_id: str
    status: ImportStatus
    requested_by: AuditActor | None = Field(description="null: the weekly cron")
    attempts: int
    created_at: UtcDateTime
    started_at: UtcDateTime | None
    finished_at: UtcDateTime | None
    stats: dict = Field(
        description="fetched, skipped (by reason), collapsed, notLongListed, staged, new, duplicates, "
        "decided, requests, retries"
    )
    error: str | None


class CandidateMatch(CamelModel):
    """The catalog place a candidate resembles (DUPLICATE), became (APPROVED) or was merged into (MERGED)."""

    place_id: str
    name: str | None = Field(description="null if that place no longer exists")
    status: CatalogStatus | None
    similarity: float | None = Field(description="0..1, names compared with pg_trgm (DUPLICATE only)")
    distance_m: int | None = Field(description="metres between the two (DUPLICATE only)")


class CandidateOut(CamelModel):
    id: int
    osm_ref: str = Field(examples=["way/24341353"])
    osm_url: str = Field(examples=["https://www.openstreetmap.org/way/24341353"])
    city_id: str
    run_id: int
    name: str
    category: PlaceCategory
    latitude: float
    longitude: float
    tags: dict
    status: CandidateStatus
    match: CandidateMatch | None
    reviewed_by: AuditActor | None
    reviewed_at: UtcDateTime | None
    note: str | None
    created_at: UtcDateTime
    updated_at: UtcDateTime


class CandidatePage(CamelModel):
    items: list[CandidateOut]
    next_before: int | None = Field(description="pass as ?before= for the next (older) page; null = the end")


class CandidateApproval(CamelModel):
    """What OpenStreetMap doesn't know. Name, category and id default to the candidate's (and a suggested id)."""

    model_config = ConfigDict(extra="forbid")

    description: Description
    image_url: HttpsUrl
    rating: ClientFloat = Field(ge=0, le=5)
    id: PlaceSlug | None = Field(default=None, description="default: from the name, e.g. tower-of-belem")
    name: Name | None = None
    category: PlaceCategory | None = None
    ignore_duplicate: ClientBool = Field(
        default=False, description="approve a DUPLICATE anyway (it really is a different place)"
    )
    note: Note | None = None


class CandidateRejection(CamelModel):
    model_config = ConfigDict(extra="forbid")

    note: Note | None = Field(default=None, examples=["Closed since 2025"])


class CandidateMerge(CamelModel):
    model_config = ConfigDict(extra="forbid")

    place_id: PlaceSlug | None = Field(default=None, description="default: the place it was matched with")
    note: Note | None = None


class ReviewResult(CamelModel):
    candidate: CandidateOut
    place: PlaceAdmin | None = Field(description="the new place (approve) or the linked place (merge)")

