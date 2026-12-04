"""
All models in one place. Importing this package registers every table on
Base.metadata, which Alembic and the tests need.
"""

from app.models.base import Base
from app.models.catalog import CatalogState, City, Place
from app.models.catalog_admin import CatalogAudit, CityPack
from app.models.device import Device
from app.models.enums import (
    ActivityKind,
    AuditAction,
    CandidateStatus,
    CatalogStatus,
    ChangeEntity,
    DistanceUnit,
    ImportStatus,
    OperationStatus,
    PlaceCategory,
    PlaceSource,
    Platform,
    TripRole,
    UserRole,
)
from app.models.ingestion import ImportRun, PlaceCandidate
from app.models.rate_limit import RateLimitCounter
from app.models.refresh_token import RefreshToken
from app.models.sharing import TripActivity, TripInvite, TripMember
from app.models.sync import ChangeLog, SyncOperation
from app.models.trip import SavedPlace, Trip, TripReminder, TripStop
from app.models.user import User
from app.models.user_settings import UserSettings

__all__ = [
    "ActivityKind",
    "AuditAction",
    "Base",
    "CandidateStatus",
    "CatalogAudit",
    "CatalogState",
    "CatalogStatus",
    "ChangeEntity",
    "ChangeLog",
    "City",
    "CityPack",
    "Device",
    "DistanceUnit",
    "ImportRun",
    "ImportStatus",
    "OperationStatus",
    "Place",
    "PlaceCandidate",
    "PlaceCategory",
    "PlaceSource",
    "Platform",
    "RateLimitCounter",
    "RefreshToken",
    "SavedPlace",
    "SyncOperation",
    "Trip",
    "TripActivity",
    "TripInvite",
    "TripMember",
    "TripRole",
    "TripReminder",
    "TripStop",
    "User",
    "UserRole",
    "UserSettings",
]
