"""
All models in one place. Importing this package registers every table on
Base.metadata, which Alembic and the tests need.
"""

from app.models.base import Base
from app.models.catalog import CatalogState, City, Place
from app.models.device import Device
from app.models.enums import CatalogStatus, ChangeEntity, DistanceUnit, OperationStatus, PlaceCategory, Platform, UserRole
from app.models.rate_limit import RateLimitCounter
from app.models.refresh_token import RefreshToken
from app.models.sync import ChangeLog, SyncOperation
from app.models.trip import SavedPlace, Trip, TripStop
from app.models.user import User
from app.models.user_settings import UserSettings

__all__ = [
    "Base",
    "CatalogState",
    "CatalogStatus",
    "ChangeEntity",
    "ChangeLog",
    "City",
    "Device",
    "DistanceUnit",
    "OperationStatus",
    "Place",
    "PlaceCategory",
    "Platform",
    "RateLimitCounter",
    "RefreshToken",
    "SavedPlace",
    "SyncOperation",
    "Trip",
    "TripStop",
    "User",
    "UserRole",
    "UserSettings",
]
