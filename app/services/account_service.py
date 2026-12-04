"""
The traveller's own account and settings:

    MeService        GET /me, PATCH /me (display name)
    SettingsService  GET /settings, PATCH /settings
"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User, UserSettings
from app.schemas import MeUpdate, SettingsUpdate


class MeService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user

    async def update(self, data: MeUpdate) -> User:
        self.user.name = data.name
        await self.db.commit()
        return self.user


class SettingsService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user

    async def get(self) -> UserSettings:
        # The row is created with the account (AuthService.register), so it exists.
        return await self.db.get_one(UserSettings, self.user.id)

    async def update(self, data: SettingsUpdate) -> UserSettings:
        """
        Only the fields that were SENT change (model_fields_set): {} keeps
        everything, {"distanceUnit": "MI"} changes only the unit.
        """
        row = await self.get()
        sent = data.model_fields_set

        if "time_zone" in sent:
            row.time_zone = data.time_zone
        if "distance_unit" in sent:
            row.distance_unit = data.distance_unit

        await self.db.commit()
        return row
