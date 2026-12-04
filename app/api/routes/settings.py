"""
GET / PATCH /settings (under /api/v1): the traveller's account settings
(home time zone, distance unit). The theme, auto-sync and cache expiry are
NOT here: they describe the phone, not the person (app/models/user_settings.py).
"""

from fastapi import APIRouter

from app.api.deps import SettingsServiceDep
from app.schemas import SettingsResponse, SettingsUpdate

router = APIRouter(prefix="/settings", tags=["Settings"])


@router.get("", response_model=SettingsResponse)
async def read_settings(service: SettingsServiceDep):
    return await service.get()


@router.patch("", response_model=SettingsResponse)
async def update_settings(body: SettingsUpdate, service: SettingsServiceDep):
    """
    Send only what changed, e.g. `{"timeZone": "Asia/Karachi"}` or `{"distanceUnit": "MI"}`.

    **422** unknown time zone, an unknown unit, or null for a field.
    """
    return await service.update(body)
