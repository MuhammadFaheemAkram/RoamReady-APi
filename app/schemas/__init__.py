"""Request / response shapes (Pydantic). Import them from here: `from app.schemas import MeResponse`."""

from app.schemas.auth import RefreshRequest, TokenResponse, UserRegister
from app.schemas.catalog import CityResponse, PlaceResponse
from app.schemas.device import DeviceRegister, DeviceResponse
from app.schemas.geo import CitySearchHit, LocateMatch, LocateResponse, NearbyPlace, PlaceSearchHit, SearchResponse
from app.schemas.health import HealthResponse, ReadyResponse
from app.schemas.me import MeResponse, MeUpdate
from app.schemas.settings import SettingsResponse, SettingsUpdate

__all__ = [
    "CityResponse",
    "CitySearchHit",
    "DeviceRegister",
    "DeviceResponse",
    "HealthResponse",
    "LocateMatch",
    "LocateResponse",
    "MeResponse",
    "MeUpdate",
    "NearbyPlace",
    "PlaceResponse",
    "PlaceSearchHit",
    "ReadyResponse",
    "RefreshRequest",
    "SearchResponse",
    "SettingsResponse",
    "SettingsUpdate",
    "TokenResponse",
    "UserRegister",
]
