"""
Your own account (under /api/v1, login required):

    GET    /me                            who am I?
    PATCH  /me                            change your display name
    GET    /me/devices                    the installations you're logged in on
    PUT    /me/devices/{installationId}   register / update this installation (+ push token)
    DELETE /me/devices/{installationId}   stop notifications to it (logout does this too)

    POST   /me/deletion                   delete your account (Phase 4)

Phase 3 adds your saved places and trips under /me as well. Deleting an
account waited for Phase 4: with shared trips, it means handing trips over.
"""

import uuid

from fastapi import APIRouter, status

from app.api.deps import CurrentUser, DeviceServiceDep, MeServiceDep
from app.schemas import DeletionRequest, DeviceRegister, DeviceResponse, MeResponse, MeUpdate

router = APIRouter(prefix="/me", tags=["Me"])


@router.get("", response_model=MeResponse)
async def read_me(user: CurrentUser):
    return user


@router.patch("", response_model=MeResponse)
async def update_me(body: MeUpdate, service: MeServiceDep):
    """`{"name": "Sara Ahmed"}`."""
    return await service.update(body)


@router.get("/devices", response_model=list[DeviceResponse])
async def list_devices(service: DeviceServiceDep):
    """Where you're logged in, most recently seen first."""
    return await service.list()


@router.put("/devices/{installation_id}", response_model=DeviceResponse)
async def register_device(installation_id: uuid.UUID, body: DeviceRegister, service: DeviceServiceDep):
    """
    Call after login, whenever FCM gives the app a new token, and on app start
    (at most daily). Idempotent: the same call twice leaves one row.
    A token already registered by ANOTHER installation moves here.
    """
    return await service.register(installation_id, body)


@router.delete("/devices/{installation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_device(installation_id: uuid.UUID, service: DeviceServiceDep):
    """Stop notifications to that installation. Always 204 (also for ids that aren't yours)."""
    await service.remove(installation_id)


@router.post(
    "/deletion",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={429: {"description": "RATE_LIMITED: too many password attempts"}},
)
async def delete_account(body: DeletionRequest, service: MeServiceDep):
    """
    Deletes your account and your data **now**: you are logged out everywhere.

    A trip you OWN that is shared passes to its longest-standing **editor**;
    with only viewers in it, it is deleted (they are told on their next sync).
    In trips you were invited to, you leave.

    **422 WRONG_PASSWORD**: send your password again, as `{"password": "..."}`.
    """
    await service.delete_account(body.password)
