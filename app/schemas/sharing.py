"""
Phase 4's shapes: invites, members, activity, and account deletion.

THE INVITE TOKEN TRAVELS IN THE BODY, NEVER IN A URL PATH.
The plan sketched `POST /invites/{token}/accept`. But paths are written to
access logs (ours logs every request's path: app/core/middleware.py), to
proxy logs and to crash reports; a token in a log is a working key to a
trip for whoever reads the log. In a JSON body it is never logged. So:

    POST /invites/preview  {"token": "..."}   who invited me, to what?
    POST /invites/accept   {"token": "..."}   join

The SHARE LINK (roamready://invite/<token>) does carry it: that's the point
of a link. The app takes the token out of the link and POSTs it.
"""

import uuid
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, StringConstraints

from app.models.enums import ActivityKind, TripRole
from app.schemas.common import CamelModel, UtcDateTime

MAX_INVITE_USES = 20
MAX_INVITE_DAYS = 30

# secrets.token_urlsafe(32) is 43 characters of A-Z a-z 0-9 - _.
InviteToken = Annotated[str, StringConstraints(min_length=20, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")]


class InviteCreate(CamelModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["EDITOR", "VIEWER"] = Field(default="EDITOR", description="What people who join with this link can do.")
    max_uses: int = Field(default=5, ge=1, le=MAX_INVITE_USES, description="How many people can join with it.")
    expires_in_days: int = Field(default=7, ge=1, le=MAX_INVITE_DAYS)


class InviteResponse(CamelModel):
    """An invite as the owner sees it in the list. No token: the server doesn't have it (only its hash)."""

    id: uuid.UUID
    trip_id: uuid.UUID
    role: TripRole
    max_uses: int
    uses: int
    expires_at: UtcDateTime
    created_at: UtcDateTime


class InviteCreated(InviteResponse):
    """The answer to creating one: the ONLY time the token is ever shown."""

    token: str = Field(description="Shown once. Share `url`; the server only keeps the token's hash.")
    url: str = Field(examples=["roamready://invite/Q2x5..."], description="The link to share (the app's share sheet).")


class InviteTokenBody(CamelModel):
    model_config = ConfigDict(extra="forbid")

    token: InviteToken


class InvitePreview(CamelModel):
    """What the app shows before joining: "Sara invited you to Lisbon weekend as an editor"."""

    trip_id: uuid.UUID
    title: str
    city_id: str
    city_name: str
    role: TripRole
    invited_by: str | None = Field(description="The inviter's name; null if their account was deleted.")
    member_count: int
    expires_at: UtcDateTime
    already_member: bool


class InviteAccepted(CamelModel):
    trip_id: uuid.UUID
    role: TripRole = Field(description="Your role now. Already a member: your role stays as it was.")
    already_member: bool = Field(description="true: nothing changed, and the invite wasn't used up.")


class MemberRoleUpdate(CamelModel):
    model_config = ConfigDict(extra="forbid")

    role: TripRole = Field(
        description="EDITOR or VIEWER; OWNER hands the trip over (you become an editor)."
    )


class ActivityActor(CamelModel):
    user_id: uuid.UUID
    name: str


class ActivityItem(CamelModel):
    id: int
    kind: ActivityKind
    actor: ActivityActor | None = Field(description="null when the account was deleted.")
    data: dict = Field(description='What the sentence is made of, e.g. {"placeName": "Belém Tower"}.')
    text: str = Field(examples=["Ali added Belém Tower"], description="Ready to show.")
    created_at: UtcDateTime


class ActivityPage(CamelModel):
    items: list[ActivityItem] = Field(description="Newest first.")
    next_before: int | None = Field(description="Send as ?before= for older items; null at the end.")


class DeletionRequest(CamelModel):
    model_config = ConfigDict(extra="forbid")

    password: str = Field(min_length=1, max_length=200, description="Your password again (see POST /me/deletion).")
