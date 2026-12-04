"""
GET / PATCH /settings: the traveller's ACCOUNT settings
(what they are, and why the theme isn't one: app/models/user_settings.py).
"""

from pydantic import ConfigDict, Field, field_validator

from app.models.enums import DistanceUnit
from app.schemas.common import CamelModel, TimeZoneName


class SettingsResponse(CamelModel):
    time_zone: str = Field(examples=["Asia/Karachi"])
    distance_unit: DistanceUnit = Field(description="KM or MI: how the apps show distances. The API always sends METRES.")
    collaborator_alerts: bool = Field(
        description="Phase 4: push me when someone else changes a trip I share. On every phone of the account."
    )


class SettingsUpdate(CamelModel):
    """
    Send only what changed, e.g. {"distanceUnit": "MI"}.

    OPTIONAL BUT NEVER NULL (DevJourney's Phase 8 lesson): the types have no
    "| None", so /openapi.json says "string" (not "string or null"), and the
    default None only means "not sent". Sending null is refused (422), so a
    bug in an app can't erase a setting.
    """

    model_config = ConfigDict(extra="forbid")

    time_zone: TimeZoneName = Field(default=None, examples=["Asia/Karachi"])
    distance_unit: DistanceUnit = Field(default=None, examples=["MI"])
    collaborator_alerts: bool = Field(default=None, examples=[False])

    @field_validator("time_zone", "distance_unit", "collaborator_alerts", mode="before")
    @classmethod
    def not_null_when_sent(cls, value):
        # Runs only for fields that were sent. Sent as null -> refuse, with
        # a clearer message than "Input should be a valid string".
        if value is None:
            raise ValueError("can't be null; leave the field out to keep its value")
        return value
