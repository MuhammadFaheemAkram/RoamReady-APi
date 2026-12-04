"""
TRIP DAYS IN THE CITY'S CLOCK (Phase 5). Pure functions: no database.

A trip's dates are CALENDAR DATES in its city: "12 to 14 May" in Lisbon
means Lisbon's 12 May, whatever the clock says in Karachi, where the
traveller lives and plans it. So:

    trips.start_date / end_date   plain DATEs (no time, no zone): the city's calendar
    cities.time_zone              how to turn "now" into "today in that city"

WHY A DATE AND NOT A TIMESTAMP. "12 May 00:00 in Lisbon" stored as UTC is
"11 May 23:00Z". Read on a phone set to Karachi, it shows "12 May 04:00",
and in New York "11 May": the same trip would start on different days on
different phones. A DATE is the same on every phone. Only "is it today
yet?" needs a zone, and that zone is the CITY's.

DAYS ARE NUMBERS (trip_stops.day_index = 1, 2, 3...), NOT DATES. Moving the
whole trip a week later changes two fields, and every stop keeps its day:
day 2 is still day 2. Storing a date per stop would mean rewriting every
stop (and syncing every stop to every phone) when the trip moves.

Kotlin analogy: java.time.LocalDate for the dates, ZonedDateTime.now(ZoneId.of(city.timeZone))
for "today in the city". Python's datetime.date and zoneinfo.ZoneInfo are the same pair.
"""

from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

# Longer trips are rare, and the split-days planner would spread 100 stops thin.
MAX_TRIP_DAYS = 30

# "Your trip starts tomorrow" goes out at this time in the CITY, the day before.
REMINDER_LOCAL_TIME = time(18, 0)


class TripStatus(StrEnum):
    NO_DATES = "NO_DATES"
    UPCOMING = "UPCOMING"
    ONGOING = "ONGOING"
    FINISHED = "FINISHED"


def day_count(start: date, end: date) -> int:
    """12 to 14 May -> 3 days (both ends count)."""
    return (end - start).days + 1


def city_now(time_zone: str, now_utc: datetime) -> datetime:
    """The wall clock in the city at this instant (daylight saving included: zoneinfo knows the rules)."""
    return now_utc.astimezone(ZoneInfo(time_zone))


def city_today(time_zone: str, now_utc: datetime) -> date:
    return city_now(time_zone, now_utc).date()


def trip_status(start: date | None, end: date | None, today: date) -> TripStatus:
    if start is None or end is None:
        return TripStatus.NO_DATES
    if today < start:
        return TripStatus.UPCOMING
    if today > end:
        return TripStatus.FINISHED
    return TripStatus.ONGOING


def day_index_on(start: date | None, end: date | None, today: date) -> int | None:
    """Which day of the trip `today` is (1 = the first day), or None outside the trip."""
    if trip_status(start, end, today) != TripStatus.ONGOING:
        return None
    return (today - start).days + 1


def reminder_due(start: date, time_zone: str, now_utc: datetime) -> bool:
    """
    Is it time for "your trip starts tomorrow"? From 18:00 to midnight in
    the city, on the day before the trip.

    After midnight it's no longer due: the trip starts TODAY, and a late
    "starts tomorrow" would be wrong. A trip created at 21:00 the evening
    before still gets its reminder (at the next run); a trip created on its
    first day gets none.
    """
    local = city_now(time_zone, now_utc)
    return local.date() == start - timedelta(days=1) and local.time() >= REMINDER_LOCAL_TIME


def reminder_instant(start: date, time_zone: str) -> datetime:
    """When the reminder for this start date is due, as a UTC instant (18:00 the day before, in the city)."""
    local = datetime.combine(start - timedelta(days=1), REMINDER_LOCAL_TIME, tzinfo=ZoneInfo(time_zone))
    return local.astimezone(UTC)


MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def format_date_range(start: date, end: date) -> str:
    """
    For history lines: "12–14 May", "30 May – 2 Jun", "30 Dec 2026 – 2 Jan 2027".
    The apps format dates themselves (in the phone's language); this is
    only for the server's own sentences (the activity list and the push).
    """
    if start == end:
        return f"{start.day} {MONTHS[start.month - 1]}"
    if start.year != end.year:
        return f"{start.day} {MONTHS[start.month - 1]} {start.year} – {end.day} {MONTHS[end.month - 1]} {end.year}"
    if start.month != end.month:
        return f"{start.day} {MONTHS[start.month - 1]} – {end.day} {MONTHS[end.month - 1]}"
    return f"{start.day}–{end.day} {MONTHS[start.month - 1]}"
