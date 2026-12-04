"""
Trip days in the city's clock (Phase 5): pure functions, no database.
The interesting cases are the time zones: summer time, a zone far ahead of
UTC (Tokyo), and one that isn't a whole number of hours (Kolkata, +5:30).
"""

from datetime import UTC, date, datetime, timedelta

import pytest

from app.domain.trip_days import (
    TripStatus,
    city_today,
    day_count,
    day_index_on,
    format_date_range,
    reminder_due,
    reminder_instant,
    trip_status,
)

MAY_12 = date(2027, 5, 12)
MAY_14 = date(2027, 5, 14)


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def test_day_count_counts_both_ends():
    assert day_count(MAY_12, MAY_14) == 3
    assert day_count(MAY_12, MAY_12) == 1


@pytest.mark.parametrize(
    ("today", "status", "day"),
    [
        (date(2027, 5, 11), TripStatus.UPCOMING, None),
        (date(2027, 5, 12), TripStatus.ONGOING, 1),
        (date(2027, 5, 14), TripStatus.ONGOING, 3),
        (date(2027, 5, 15), TripStatus.FINISHED, None),
    ],
)
def test_status_and_current_day(today, status, day):
    assert trip_status(MAY_12, MAY_14, today) == status
    assert day_index_on(MAY_12, MAY_14, today) == day


def test_no_dates():
    assert trip_status(None, None, MAY_12) == TripStatus.NO_DATES
    assert day_index_on(None, None, MAY_12) is None


def test_today_is_the_citys_today_not_utcs():
    # 16:00 UTC on 11 May is already 12 May in Tokyo (UTC+9), still 11 May in Lisbon.
    instant = utc("2027-05-11T16:00:00")
    assert city_today("Asia/Tokyo", instant) == MAY_12
    assert city_today("Europe/Lisbon", instant) == date(2027, 5, 11)


@pytest.mark.parametrize(
    ("time_zone", "due_utc"),
    [
        ("Europe/Lisbon", "2027-05-11T17:00:00"),  # summer time: UTC+1
        ("Asia/Tokyo", "2027-05-11T09:00:00"),  # UTC+9
        ("America/New_York", "2027-05-11T22:00:00"),  # summer time: UTC-4
        ("Asia/Kolkata", "2027-05-11T12:30:00"),  # UTC+5:30
    ],
)
def test_reminder_is_due_from_18_00_in_the_city_the_day_before(time_zone, due_utc):
    due = utc(due_utc)
    assert reminder_instant(MAY_12, time_zone) == due
    assert reminder_due(MAY_12, time_zone, due)
    assert not reminder_due(MAY_12, time_zone, due - timedelta(minutes=1))


def test_reminder_follows_daylight_saving():
    # Lisbon in January is UTC+0: 18:00 there is 18:00 UTC, not 17:00.
    january_start = date(2027, 1, 20)
    assert reminder_instant(january_start, "Europe/Lisbon") == utc("2027-01-19T18:00:00")
    assert not reminder_due(january_start, "Europe/Lisbon", utc("2027-01-19T17:30:00"))
    assert reminder_due(january_start, "Europe/Lisbon", utc("2027-01-19T18:00:00"))


def test_reminder_is_not_due_once_the_trip_has_started():
    # Midnight in Lisbon (23:00 UTC in May): "starts tomorrow" would now be wrong.
    assert reminder_due(MAY_12, "Europe/Lisbon", utc("2027-05-11T22:59:00"))
    assert not reminder_due(MAY_12, "Europe/Lisbon", utc("2027-05-11T23:00:00"))
    # Two days before: not yet.
    assert not reminder_due(MAY_12, "Europe/Lisbon", utc("2027-05-10T20:00:00"))


@pytest.mark.parametrize(
    ("start", "end", "text"),
    [
        (date(2027, 5, 12), date(2027, 5, 14), "12–14 May"),
        (date(2027, 5, 12), date(2027, 5, 12), "12 May"),
        (date(2027, 5, 30), date(2027, 6, 2), "30 May – 2 Jun"),
        (date(2026, 12, 30), date(2027, 1, 2), "30 Dec 2026 – 2 Jan 2027"),
    ],
)
def test_format_date_range(start, end, text):
    assert format_date_range(start, end) == text
