"""Request / response shapes (Pydantic). Import them from here: `from app.schemas import MeResponse`."""

from app.schemas.auth import RefreshRequest, TokenResponse, UserRegister
from app.schemas.catalog import CityResponse, PlaceResponse
from app.schemas.device import DeviceRegister, DeviceResponse
from app.schemas.health import HealthResponse, ReadyResponse
from app.schemas.me import MeResponse, MeUpdate
from app.schemas.settings import SettingsResponse, SettingsUpdate

__all__ = [
    "CityResponse",
    "DeviceRegister",
    "DeviceResponse",
    "HealthResponse",
    "MeResponse",
    "MeUpdate",
    "PlaceResponse",
    "ReadyResponse",
    "RefreshRequest",
    "SettingsResponse",
    "SettingsUpdate",
    "TokenResponse",
    "UserRegister",
]
