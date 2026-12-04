"""
Phase 3's shapes: the operations a phone PUSHES, the changes it PULLS, and
the trip / saved-place records both carry.

PUSH: a list of OPERATIONS, each one thing the traveller did offline

    {"operations": [
      {"opId": "6f1c...", "type": "CREATE_TRIP", "tripId": "9b2e...", "cityId": "lisbon", "title": "Lisbon weekend"},
      {"opId": "a83d...", "type": "ADD_STOP", "stopId": "c41a...", "tripId": "9b2e...", "placeId": "belem-tower", "sortKey": "V"},
      {"opId": "07be...", "type": "SET_STOP_VISITED", "stopId": "c41a...", "visited": true}
    ]}

WHY OPERATIONS, AND NOT "HERE IS MY WHOLE TRIP"? Two phones edit the same
trip offline: one renames it, the other ticks a stop as visited. Sending
whole trips, the second push would overwrite the first one's title with
the old one. Operations each touch ONE field of ONE row, so both survive.
(Two operations on the SAME field: the one pushed last wins, and both
phones pull the result.)

`type` picks the operation's shape (a DISCRIMINATED UNION): Pydantic reads
`type` first, then checks the fields that operation needs. A wrong shape
(an unknown type, a missing field, a bad sort key) is a 422 for the whole
push: that's a bug in the app. A rule the server enforces ("that place
isn't in Lisbon") REJECTS just that one operation (PushResult.reason), and
the rest go on.

PHASE 5 adds three operations (and an optional field):

    SET_TRIP_DATES     {"tripId", "startDate": "2027-05-12", "endDate": "2027-05-14"}   (both null: no dates)
    SET_STOP_DAY       {"stopId", "dayIndex": 2}                                       (null: not scheduled)
    SET_STOP_NOTE      {"stopId", "note": "Book tickets online"}                       (null or "": no note)
    SET_STOP_VISITED   + optional "visitedAt": when the traveller ticked it, offline

/optimize and /split-days answer with ready-made MOVE_STOP / SET_STOP_DAY
operations (without opIds): the app adds an opId to each and pushes them.
"""

import uuid
from datetime import date
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from app.domain.fractional_index import MAX_KEY_LENGTH, is_valid_key
from app.domain.trip_days import MAX_TRIP_DAYS, TripStatus
from app.models.enums import OperationStatus, PlaceCategory, TripRole
from app.schemas.common import CamelModel, ClientBool, ClientDateTime, NotANumberDate, UtcDateTime

MAX_OPERATIONS_PER_PUSH = 100

PlaceId = Annotated[str, StringConstraints(min_length=1, max_length=80)]
CityId = Annotated[str, StringConstraints(min_length=1, max_length=60)]
TripTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
DayIndex = Annotated[int, Field(ge=1, le=MAX_TRIP_DAYS, examples=[2])]
StopNote = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
# A sanity range: a typo like year 20027 is an app bug (422), not a trip.
TripDate = Annotated[date, Field(ge=date(2000, 1, 1), le=date(2100, 12, 31), examples=["2027-05-12"]), NotANumberDate]


def _check_sort_key(value: str) -> str:
    if not is_valid_key(value):
        raise ValueError(
            f"A sort key is 1 to {MAX_KEY_LENGTH} characters from 0-9, A-Z, a-z, not ending in 0 "
            "(app/domain/fractional_index.py)"
        )
    return value


# Phase 8: the rule is also in the SCHEMA (pattern + length), so the apps'
# generated code and Schemathesis know it; _check_sort_key stays the source of truth.
SORT_KEY_PATTERN = rf"^[0-9A-Za-z]{{0,{MAX_KEY_LENGTH - 1}}}[1-9A-Za-z]$"
SortKey = Annotated[
    str,
    Field(examples=["V"], min_length=1, max_length=MAX_KEY_LENGTH, pattern=SORT_KEY_PATTERN),
    AfterValidator(_check_sort_key),  # after the Field, or the pattern isn't documented
]


class OperationBase(CamelModel):
    op_id: uuid.UUID = Field(description="A UUID the app generates once per operation. Retrying a push reuses it.")


class SavePlaceOp(OperationBase):
    type: Literal["SAVE_PLACE"]
    place_id: PlaceId


class UnsavePlaceOp(OperationBase):
    type: Literal["UNSAVE_PLACE"]
    place_id: PlaceId


class CreateTripOp(OperationBase):
    type: Literal["CREATE_TRIP"]
    trip_id: uuid.UUID
    city_id: CityId
    title: TripTitle


class RenameTripOp(OperationBase):
    type: Literal["RENAME_TRIP"]
    trip_id: uuid.UUID
    title: TripTitle


class DeleteTripOp(OperationBase):
    type: Literal["DELETE_TRIP"]
    trip_id: uuid.UUID


class AddStopOp(OperationBase):
    type: Literal["ADD_STOP"]
    stop_id: uuid.UUID
    trip_id: uuid.UUID
    place_id: PlaceId
    sort_key: SortKey


class MoveStopOp(OperationBase):
    type: Literal["MOVE_STOP"]
    stop_id: uuid.UUID
    sort_key: SortKey


class SetStopVisitedOp(OperationBase):
    type: Literal["SET_STOP_VISITED"]
    stop_id: uuid.UUID
    visited: ClientBool
    visited_at: ClientDateTime | None = Field(
        default=None,
        description="Phase 5, optional: when the traveller ticked it (the phone's clock, with an offset). "
        "Ticked offline at 10:00 and pushed at 20:00 is still 'visited at 10:00'. Left out: the push's "
        "time. A time in the future is taken as now.",
    )

    @model_validator(mode="after")
    def needs_offset(self):
        if self.visited_at is not None and self.visited_at.tzinfo is None:
            raise ValueError("visitedAt needs a time zone offset (e.g. 2027-05-12T10:15:00Z)")
        return self


class RemoveStopOp(OperationBase):
    type: Literal["REMOVE_STOP"]
    stop_id: uuid.UUID


class SetTripDatesOp(OperationBase):
    """
    Calendar dates in the trip's CITY (app/domain/trip_days.py): "12 to 14
    May" in Lisbon. Both or neither (null + null removes the dates).

    Shape errors are 422 (an app bug): one date without the other, the
    end before the start. A trip longer than 30 days is a RULE: REJECTED
    with TRIP_TOO_LONG, like any other rule.
    """

    type: Literal["SET_TRIP_DATES"]
    trip_id: uuid.UUID
    start_date: TripDate | None
    end_date: TripDate | None

    @model_validator(mode="after")
    def both_or_neither(self):
        if (self.start_date is None) != (self.end_date is None):
            raise ValueError("send both startDate and endDate, or both null to remove the dates")
        if self.start_date is not None and self.end_date < self.start_date:
            raise ValueError("endDate is before startDate")
        return self


class SetStopDayOp(OperationBase):
    """Which day of the trip (1 = the first). null: back to "not scheduled". The trip needs dates."""

    type: Literal["SET_STOP_DAY"]
    stop_id: uuid.UUID
    day_index: DayIndex | None


class SetStopNoteOp(OperationBase):
    """A short note on a stop ("Book tickets online"). null or "" (after trimming) removes it."""

    type: Literal["SET_STOP_NOTE"]
    stop_id: uuid.UUID
    note: StopNote | None


Operation = Annotated[
    SavePlaceOp
    | UnsavePlaceOp
    | CreateTripOp
    | RenameTripOp
    | DeleteTripOp
    | AddStopOp
    | MoveStopOp
    | SetStopVisitedOp
    | RemoveStopOp
    | SetTripDatesOp
    | SetStopDayOp
    | SetStopNoteOp,
    Field(discriminator="type"),
]


class PushRequest(CamelModel):
    operations: list[Operation] = Field(
        min_length=1,
        max_length=MAX_OPERATIONS_PER_PUSH,
        description="Applied IN THIS ORDER (create a trip, then add stops to it). At most 100 per push.",
    )


class PushResult(CamelModel):
    op_id: uuid.UUID
    status: OperationStatus
    reason: str | None = Field(
        default=None, examples=["PLACE_IN_OTHER_CITY"], description="Why it was rejected (a code the app can switch on)."
    )
    message: str | None = Field(default=None, description="The same, for a person (logs, the Sync Center).")


class PushResponse(CamelModel):
    """One result per operation, in the same order."""

    results: list[PushResult]


# ------------------------------------------------------------------ records
# What a pull (and the REST reads) return for each kind of row.


class PlaceSnapshot(CamelModel):
    place_id: str
    city_id: str
    name: str
    description: str
    category: PlaceCategory
    image_url: str
    rating: float
    latitude: float
    longitude: float


class SavedPlaceRecord(PlaceSnapshot):
    city_name: str
    saved_at: UtcDateTime


class TripRecord(CamelModel):
    id: uuid.UUID
    city_id: str
    title: str
    owner_id: uuid.UUID
    role: TripRole = Field(
        description="YOUR role in this trip (Phase 4): OWNER, EDITOR or VIEWER. The app shows edit "
        "controls only for OWNER / EDITOR, and Share / members management only for OWNER."
    )
    start_date: date | None = Field(
        description="Phase 5: the first day, a calendar date in the CITY's time zone (the city's timeZone). "
        "null: no dates yet."
    )
    end_date: date | None = Field(description="The last day (included). Both dates or neither.")
    created_at: UtcDateTime
    updated_at: UtcDateTime


class StopRecord(PlaceSnapshot):
    id: uuid.UUID
    trip_id: uuid.UUID
    sort_key: str = Field(description="Order the stops by sortKey, then id: byte order (\"B\" < \"a\").")
    visited: bool
    visited_at: UtcDateTime | None = Field(description="Phase 5: when it was ticked. null when not visited.")
    day_index: int | None = Field(
        description="Phase 5: which day of the trip (1 = the first). null: not scheduled. A day's stops "
        "are the trip's stops with that dayIndex, in the trip's order."
    )
    note: str | None = Field(description="Phase 5: the travellers' note on this stop.")
    added_at: UtcDateTime
    updated_at: UtcDateTime


class MemberRecord(CamelModel):
    """
    One person in a trip (Phase 4). Key on the phone: (tripId, userId); the
    change's `id` is "<tripId>:<userId>". No email: members see each other's
    names only.
    """

    trip_id: uuid.UUID
    user_id: uuid.UUID
    name: str
    role: TripRole
    joined_at: UtcDateTime


# What a Change can be about. (change_log also has TRIP_ACCESS rows, but the
# pull turns those into TRIP / STOP / MEMBER changes: app/services/sync_pull.py.)
ChangeKind = Literal["SAVED_PLACE", "TRIP", "STOP", "MEMBER"]


class Change(CamelModel):
    """
    "This row is now like this" (or "this row is gone"). The app UPSERTS
    the record, or deletes the row when `deleted` is true. Applying the same
    change twice is harmless, which is what makes retries safe.
    """

    entity: ChangeKind
    id: str = Field(
        description="The row's key: a placeId for SAVED_PLACE, a UUID for TRIP and STOP, "
        '"<tripId>:<userId>" for MEMBER.'
    )
    deleted: bool = Field(
        description="Delete the row locally. A deleted TRIP also takes its stops and members "
        "with it (the trip was deleted, or you are no longer in it)."
    )
    record: SavedPlaceRecord | TripRecord | StopRecord | MemberRecord | None = Field(description="null when deleted.")


class PullResponse(CamelModel):
    changes: list[Change]
    cursor: str = Field(description="Send it back as ?cursor= next time. Opaque: don't parse it.")
    has_more: bool = Field(description="true: pull again right away with the new cursor.")


# ------------------------------------------------------------- REST reads


class TripTiming(CamelModel):
    """
    Phase 5, computed at READ time from the dates and the CITY's clock. Not
    in the pull's TripRecord: it changes at midnight in the city without
    any edit, so a synced copy would go stale. The apps compute the same
    from startDate / endDate and the city's timeZone when offline.
    """

    status: TripStatus = Field(description="NO_DATES, UPCOMING, ONGOING or FINISHED, today in the city.")
    day_count: int | None = Field(description="How many days (null without dates).")
    current_day: int | None = Field(description="Today's day of the trip in the city (1 = the first), if ONGOING.")


class TripSummary(TripRecord, TripTiming):
    stop_count: int
    visited_count: int
    member_count: int = Field(description="1 = not shared (just you).")


class TripDetail(TripRecord, TripTiming):
    stops: list[StopRecord] = Field(description="In order.")
    members: list[MemberRecord] = Field(description="The owner first, then by joining date.")
