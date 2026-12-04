"""
Shared trips (Phase 4). All need a login and answer `Cache-Control: private,
no-store` (app/core/middleware.py).

THE FLOW, as the apps do it (7B):
    Sara  POST /me/trips/{id}/invites {"role": "EDITOR"}   -> url roamready://invite/<token>
          the share sheet sends the link (WhatsApp, Messages...)
    Ali   taps it; the app opens and reads the token from the link
          POST /invites/preview {"token": ...}             -> "Sara invited you to Lisbon weekend"
          POST /invites/accept  {"token": ...}             -> joined
          GET  /me/sync/pull                               -> the whole trip arrives
    Sara  gets a push "Ali joined"; her next pull has Ali in the member list

The token goes in a JSON BODY, never in the path (app/schemas/sharing.py: paths end up in logs).

WHO MAY (app/services/trip_access.py):
    invites, roles, removing people     the owner
    members, activity                   any member
    leave                               anyone but the owner (hand the trip over first)
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status

from app.api.deps import SharingServiceDep
from app.schemas import (
    ActivityPage,
    InviteAccepted,
    InviteCreate,
    InviteCreated,
    InvitePreview,
    InviteResponse,
    InviteTokenBody,
    MemberRoleUpdate,
)
from app.schemas.sync import MemberRecord

router = APIRouter(tags=["Shared trips"])

INVITE_ERRORS = {
    404: {"description": "INVITE_NOT_FOUND"},
    410: {"description": "INVITE_EXPIRED, INVITE_REVOKED, INVITE_USED_UP or TRIP_DELETED"},
}


@router.post("/me/trips/{trip_id}/invites", response_model=InviteCreated, status_code=status.HTTP_201_CREATED,
             responses={409: {"description": "TOO_MANY_INVITES"}})
async def create_invite(trip_id: uuid.UUID, body: InviteCreate, service: SharingServiceDep):
    """
    **Owner only.** A share link for EDITOR or VIEWER, for `maxUses` people,
    valid `expiresInDays`. The `token` is in this answer **only**: the server
    keeps its hash, so a lost link can't be shown again (make a new one).
    """
    return await service.create_invite(trip_id, body)


@router.get("/me/trips/{trip_id}/invites", response_model=list[InviteResponse])
async def list_invites(trip_id: uuid.UUID, service: SharingServiceDep):
    """**Owner only.** The links that still work, newest first (without tokens)."""
    return await service.list_invites(trip_id)


@router.delete("/me/trips/{trip_id}/invites/{invite_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_invite(trip_id: uuid.UUID, invite_id: uuid.UUID, service: SharingServiceDep):
    """**Owner only.** The link stops working at once. Revoking twice is fine."""
    await service.revoke_invite(trip_id, invite_id)


@router.post("/invites/preview", response_model=InvitePreview, responses=INVITE_ERRORS)
async def preview_invite(body: InviteTokenBody, service: SharingServiceDep):
    """What the link is for, before joining. Changes nothing."""
    return await service.preview(body.token)


@router.post("/invites/accept", response_model=InviteAccepted,
             responses={**INVITE_ERRORS, 409: {"description": "TRIP_MEMBERS_FULL"}})
async def accept_invite(body: InviteTokenBody, service: SharingServiceDep):
    """
    Join the trip. Already a member: `alreadyMember: true`, nothing changes.
    Then pull (`GET /me/sync/pull`): the trip, its stops and members arrive.
    """
    return await service.accept(body.token)


@router.get("/me/trips/{trip_id}/members", response_model=list[MemberRecord])
async def list_members(trip_id: uuid.UUID, service: SharingServiceDep):
    """Everyone in the trip: the owner first, then by joining date."""
    return await service.list_members(trip_id)


@router.patch("/me/trips/{trip_id}/members/{user_id}", response_model=MemberRecord,
              responses={409: {"description": "Changing your own role (hand the trip over instead)"}})
async def change_member_role(trip_id: uuid.UUID, user_id: uuid.UUID, body: MemberRoleUpdate, service: SharingServiceDep):
    """
    **Owner only.** `EDITOR` / `VIEWER`, or `OWNER` to hand the trip over
    (you become an editor).
    """
    return await service.change_role(trip_id, user_id, body.role)


@router.delete("/me/trips/{trip_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT,
               responses={409: {"description": "OWNER_CANNOT_LEAVE"}})
async def remove_member(trip_id: uuid.UUID, user_id: uuid.UUID, service: SharingServiceDep):
    """**Owner only.** Their phones drop the trip on their next sync."""
    await service.remove_member(trip_id, user_id)


@router.post("/me/trips/{trip_id}/leave", status_code=status.HTTP_204_NO_CONTENT,
             responses={409: {"description": "OWNER_CANNOT_LEAVE"}})
async def leave_trip(trip_id: uuid.UUID, service: SharingServiceDep):
    """Leave a trip you were invited to. The owner must hand it over first (or delete it)."""
    await service.leave(trip_id)


@router.get("/me/trips/{trip_id}/activity", response_model=ActivityPage)
async def trip_activity(
    trip_id: uuid.UUID,
    service: SharingServiceDep,
    before: Annotated[int | None, Query(ge=1, description="nextBefore from the previous page.")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
):
    """The trip's history, newest first: "Ali added Belém Tower". Any member."""
    return await service.activity(trip_id, before, limit)
