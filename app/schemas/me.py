"""GET /me and PATCH /me: the logged-in traveller's own account."""

import uuid

from pydantic import ConfigDict, Field

from app.models.enums import UserRole

from app.schemas.auth import DisplayName
from app.schemas.common import CamelModel, UtcDateTime


class MeResponse(CamelModel):
    """Your account. `email` is private: it only ever appears here."""

    id: uuid.UUID
    email: str
    name: str
    role: UserRole = Field(description="TRAVELLER, EDITOR or ADMIN. The apps only use TRAVELLER; the others are for the content tools (Phase 6).")
    created_at: UtcDateTime


class MeUpdate(CamelModel):
    """PATCH /me: change your display name. (Email and password changes are not in this project.)"""

    model_config = ConfigDict(extra="forbid")

    name: DisplayName
