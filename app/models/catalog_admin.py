"""
Phase 6: the catalog's OFFLINE PACKS and its AUDIT LOG.

    city_packs      one row per built pack: lisbon v7 -> lisbon.3f9c….json.gz
    catalog_audit   one row per editor change: who, what, from -> to

CITY PACKS ARE CONTENT-ADDRESSED. A pack's file name contains the SHA-256
of its content, so a file NEVER changes once written: new content = a new
name. That's what lets a CDN (and the phone) keep it forever
(Cache-Control: immutable), and the manifest (GET /packs/manifest) is the
only thing that says which file is current. The full story:
app/services/pack_builder.py.

The row's key is (city, sha256): the same content is the same pack. The
`format` column is the pack's JSON layout version: bump PACK_FORMAT and
every city gets a new pack, even at the same content version.

THE AUDIT LOG is written in the SAME transaction as the edit it describes
(app/services/catalog_admin.py): an edit without its audit row, or an
audit row for an edit that rolled back, can't exist. `changes` holds only
the fields that changed: {"name": {"from": "Lisboa", "to": "Lisbon"}}.
The actor is SET NULL when their account is deleted: the change stays,
"by a former editor".
"""

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Enum, ForeignKey, Identity, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import AuditAction


class CityPack(Base):
    __tablename__ = "city_packs"
    __table_args__ = (
        # The manifest's question: "the newest pack of each city".
        Index("ix_city_packs_city_id_version", "city_id", "version"),
    )

    city_id: Mapped[str] = mapped_column(ForeignKey("cities.id", ondelete="CASCADE"), primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    # The city's content_version this pack was built from.
    version: Mapped[int] = mapped_column(Integer)
    format: Mapped[int] = mapped_column(Integer)
    file_name: Mapped[str] = mapped_column(String(120))
    place_count: Mapped[int] = mapped_column(Integer)
    raw_bytes: Mapped[int] = mapped_column(Integer)  # the JSON
    gzip_bytes: Mapped[int] = mapped_column(Integer)  # the file (what a phone downloads)
    built_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CatalogAudit(Base):
    __tablename__ = "catalog_audit"
    __table_args__ = (
        # "The history of Lisbon, newest first" (keyset paging by id).
        Index("ix_catalog_audit_city_id_id", "city_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    action: Mapped[AuditAction] = mapped_column(Enum(AuditAction, name="audit_action"))
    city_id: Mapped[str] = mapped_column(ForeignKey("cities.id", ondelete="CASCADE"))
    place_id: Mapped[str | None] = mapped_column(String(80))
    changes: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    # The city's content_version AFTER this change: "this edit made Lisbon v8".
    city_version: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
