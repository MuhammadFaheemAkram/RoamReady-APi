"""
All models in one place. Importing this package registers every table on
Base.metadata, which Alembic and the tests need.
"""

from app.models.base import Base
from app.models.catalog import CatalogState, City, Place
from app.models.device import Device
from app.models.enums import CatalogStatus, DistanceUnit, PlaceCategory, Platform, UserRole
from app.models.rate_limit import RateLimitCounter
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.models.user_settings import UserSettings

__all__ = [
    "Base",
    "CatalogState",
    "CatalogStatus",
    "City",
    "Device",
    "DistanceUnit",
    "Place",
    "PlaceCategory",
    "Platform",
    "RateLimitCounter",
    "RefreshToken",
    "User",
    "UserRole",
    "UserSettings",
]
