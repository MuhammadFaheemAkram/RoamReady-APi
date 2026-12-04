"""
Phase 7: IMPORTING PLACES FROM OPENSTREETMAP, the two staging tables.

    import_runs        one row per "import Lisbon from OpenStreetMap": who asked,
                       its state, its lease, what it found (stats)
    place_candidates   one row per OpenStreetMap element found, waiting for an
                       editor: approve (a new place), reject, or merge (it's
                       a place we already have)

WHY STAGE AT ALL, INSTEAD OF WRITING PLACES DIRECTLY?
OpenStreetMap is written by volunteers: a "museum" may be closed, a name
may be in Portuguese only, the same museum may be a node AND a building.
Nothing reaches travellers until a person has looked at it. The staging
table is that waiting room (a "moderation queue").

ONE ROW PER OSM ELEMENT, FOREVER. `osm_ref` ("way/24341353") is UNIQUE.
Every import UPSERTS into it (INSERT ... ON CONFLICT (osm_ref) DO UPDATE):
  - a second import of Lisbon doesn't create a second "Torre de Belém";
  - a run that crashed half-way can simply run again: what it staged
    before the crash is updated, not duplicated ("resumes without
    duplicates");
  - an editor's decision sticks: the update only touches OPEN candidates
    (NEW / DUPLICATE), so a rejected element stays rejected next week.

THE LEASE. A RUNNING run has `heartbeat_at`, renewed after every batch.
A worker may take over a RUNNING run only if its heartbeat is older than
the lease (a dead worker), so two workers never import the same run at
once, and a crashed run is finished by the next attempt.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin
from app.models.enums import CandidateStatus, ImportStatus, PlaceCategory
from app.models.geo import POINT_FROM_LAT_LNG, Geography


class ImportRun(Base):
    __tablename__ = "import_runs"
    __table_args__ = (
        # At most ONE open run per city: "Import Lisbon" twice gives 409,
        # and the weekly cron skips a city that is still importing. The
        # database enforces it, so two clicks at the same moment can't both win.
        Index(
            "uq_import_runs_open_city",
            "city_id",
            unique=True,
            postgresql_where=text("status IN ('QUEUED', 'RUNNING')"),
        ),
        Index("ix_import_runs_city_id_id", "city_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    city_id: Mapped[str] = mapped_column(ForeignKey("cities.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(String(20), default="OSM")
    status: Mapped[ImportStatus] = mapped_column(Enum(ImportStatus, name="import_status"), default=ImportStatus.QUEUED)
    # NULL = the weekly cron asked (or the account was deleted since).
    requested_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # {"fetched", "skipped", "collapsed", "staged", "new", "duplicates",
    #  "decided", "requests", "retries"}: see app/services/ingestion.py.
    stats: Mapped[dict] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    error: Mapped[str | None] = mapped_column(Text)

    def __repr__(self) -> str:
        return f"<ImportRun {self.id} {self.city_id} {self.status}>"


class PlaceCandidate(TimestampMixin, Base):
    __tablename__ = "place_candidates"
    __table_args__ = (
        CheckConstraint(r"osm_ref ~ '^(node|way|relation)/[0-9]+$'", name="osm_ref_format"),
        CheckConstraint("latitude BETWEEN -90 AND 90", name="latitude_range"),
        CheckConstraint("longitude BETWEEN -180 AND 180", name="longitude_range"),
        # The moderation queue: "Lisbon's NEW candidates, newest first".
        Index("ix_place_candidates_city_status_id", "city_id", "status", "id"),
        Index("ix_place_candidates_run_id", "run_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    # UNIQUE: the upsert's conflict target (see the module docstring).
    osm_ref: Mapped[str] = mapped_column(String(40), unique=True)
    city_id: Mapped[str] = mapped_column(ForeignKey("cities.id", ondelete="CASCADE"))
    # The LAST run that saw it (a run's duplicate check looks at its own candidates).
    run_id: Mapped[int] = mapped_column(ForeignKey("import_runs.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(120))
    category: Mapped[PlaceCategory] = mapped_column(Enum(PlaceCategory, name="place_category"))
    latitude: Mapped[float] = mapped_column(Float)
    longitude: Mapped[float] = mapped_column(Float)
    location: Mapped[object] = mapped_column(
        Geography("Point"), Computed(POINT_FROM_LAT_LNG, persisted=True), deferred=True, deferred_raiseload=True
    )
    # The element's useful tags as OpenStreetMap has them: every name
    # (name, name:en, int_name), wikidata, website, opening hours...
    tags: Mapped[dict] = mapped_column(JSONB, default=dict)
    status: Mapped[CandidateStatus] = mapped_column(
        Enum(CandidateStatus, name="candidate_status"), default=CandidateStatus.NEW
    )
    # DUPLICATE: the similar place. APPROVED: the place it became. MERGED: the place it is.
    matched_place_id: Mapped[str | None] = mapped_column(ForeignKey("places.id", ondelete="SET NULL"))
    similarity: Mapped[float | None] = mapped_column(Float)  # 0..1, pg_trgm, for DUPLICATE
    distance_m: Mapped[float | None] = mapped_column(Float)  # metres to matched_place_id, for DUPLICATE
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    review_note: Mapped[str | None] = mapped_column(String(300))

    def __repr__(self) -> str:
        return f"<PlaceCandidate {self.osm_ref} {self.status}>"
