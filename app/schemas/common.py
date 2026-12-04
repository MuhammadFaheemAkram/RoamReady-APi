"""
Building blocks shared by all schemas (carried over from ConnectHub).

DATES ON THE WIRE
-----------------
Every instant leaves the API as ISO-8601 in UTC: "2026-12-01T09:30:00Z".
PostgreSQL returns TIMESTAMPTZ values as aware datetimes in UTC (the engine
sets the session time zone, app/core/database.py), and `UtcDateTime` below
writes them with a "Z". The phone parses that into an Instant / Date and
formats it in ITS OWN time zone ("Yesterday 14:05"). The server never sends
pre-formatted text like "2h ago".

ONE EXCEPTION, ON PURPOSE (from Phase 5): a trip's dates ("2026-12-20") are
CALENDAR days in the city's time zone, not instants, so they travel as
"YYYY-MM-DD" without a Z.
"""

from datetime import UTC, date, datetime
from typing import Annotated
from zoneinfo import available_timezones

from pydantic import AfterValidator, AwareDatetime, BaseModel, BeforeValidator, ConfigDict, PlainSerializer, StrictBool, StringConstraints
from pydantic.alias_generators import to_camel


class CamelModel(BaseModel):
    """
    snake_case in Python (`estimated_minutes`), camelCase in JSON (`estimatedMinutes`), the
    keys the Android and iOS DTOs use. Converted automatically both ways.

      from_attributes=True  -> can be built straight from a SQLAlchemy object
      populate_by_name=True -> snake_case input also accepted (handy in tests)
    """

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
    )


def _as_utc_z(value: datetime) -> str:
    """2026-12-01 09:30:00.123+00:00 -> "2026-12-01T09:30:00.123Z" (milliseconds, UTC, "Z")."""
    if value.tzinfo is None:
        raise ValueError("Naive datetime reached the API: every instant must be timezone-aware")
    utc = value.astimezone(UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


# Out: always "YYYY-MM-DDTHH:MM:SS.mmmZ". Milliseconds: both platforms' ISO
# parsers handle them (java.time.Instant.parse; ISO8601FormatStyle with
# fractional seconds on iOS), and microseconds would be noise for a phone.
UtcDateTime = Annotated[datetime, PlainSerializer(_as_utc_z, return_type=str)]


# In: an ISO-8601 instant WITH its offset ("2026-12-03T09:00:00Z" or
# "...+05:00"), and nothing else.
# Pydantic on its own also reads a NUMBER as Unix time: {"occurredAt": 0}
# became 1970-01-01, and 1764766800000 (milliseconds, Java's
# System.currentTimeMillis()) was quietly guessed to be milliseconds. A phone
# that sends a number has a bug; better a 422 the developer sees today than
# a trip edited in 1970 (DevJourney's Phase 8: found by Schemathesis, which sends
# whatever the schema does NOT allow).
def _looks_like_a_number(text: str) -> bool:
    # float() knows every spelling Pydantic would take as Unix time: "0.5",
    # "1764766800", "7.5e-238" (a regex missed that one; Schemathesis didn't).
    try:
        float(text)
    except ValueError:
        return False
    return True


def _refuse_numbers(value: object) -> object:
    # bool is an int in Python: True would be 1970-01-01T00:00:01Z.
    if isinstance(value, int | float) or (isinstance(value, str) and _looks_like_a_number(value)):
        raise ValueError('Use an ISO-8601 date-time with its offset, e.g. "2026-12-03T09:00:00Z"')
    return value


ClientDateTime = Annotated[AwareDatetime, BeforeValidator(_refuse_numbers)]


# The same for a calendar DATE (Phase 8): Pydantic reads 0 as 1970-01-01.
def _refuse_numbers_for_a_date(value: object) -> object:
    if isinstance(value, int | float) or (isinstance(value, str) and _looks_like_a_number(value)):
        raise ValueError('Use a calendar date, e.g. "2027-05-12"')
    return value


NotANumberDate = BeforeValidator(_refuse_numbers_for_a_date)  # after any Field(ge=, le=): see NotABoolean
ClientDate = Annotated[date, NotANumberDate]

# In: true or false, and nothing else (Phase 8). Pydantic on its own reads
# 0, 1, "yes", "off" as booleans: {"tripReminders": 0} was quietly accepted
# (Schemathesis: "schema-violating request accepted"). The schema says
# boolean, so the API now says so too.
ClientBool = StrictBool


# A NUMBER, and not a boolean (Phase 8): `true` is an int in Python, so
# Pydantic read {"longitude": false} as 0.0, a place in the Gulf of Guinea.
# Not StrictFloat: that would refuse 38 (a JSON integer) as a latitude.
def _refuse_booleans(value: object) -> object:
    if isinstance(value, bool):
        raise ValueError("Use a number, not true/false")
    return value


# The marker goes AFTER any Field(ge=..., le=...) in an Annotated: Pydantic
# then still documents them as minimum / maximum (put first, the schema got
# raw "ge" / "le" keys that no client understands; the check itself worked).
NotABoolean = BeforeValidator(_refuse_booleans)
ClientFloat = Annotated[float, NotABoolean]


# Loaded once: the set of IANA names this Python knows ("Asia/Karachi", ...).
KNOWN_TIME_ZONES = available_timezones()


def check_time_zone(value: str) -> str:
    if value not in KNOWN_TIME_ZONES:
        raise ValueError("Unknown time zone. Use an IANA name such as Asia/Karachi or Europe/London")
    return value


TimeZoneName = Annotated[str, StringConstraints(strip_whitespace=True, max_length=64), AfterValidator(check_time_zone)]
