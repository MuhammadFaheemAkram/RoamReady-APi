"""
"YOUR TRIP STARTS TOMORROW" (Phase 5): a CRON job, every 15 minutes.

    send_trip_reminders()   arq cron: minute 0, 15, 30, 45 (and once when the worker starts)

WHEN: 18:00 in the trip's CITY, the day before it starts. Lisbon at 18:00
is 17:00 UTC in summer and 18:00 UTC in winter; Tokyo's 18:00 is 09:00
UTC. So there is no single "18:00 job": every run asks, for each trip
starting around tomorrow, "is it past 18:00 on the day before, in ITS
city?" (app/domain/trip_days.py, with zoneinfo doing daylight saving).

WHY EVERY 15 MINUTES, NOT EVERY HOUR? Some time zones are not whole hours
away from UTC (India +5:30, Nepal +5:45). Every 15 minutes, a reminder is
at most 15 minutes late anywhere. (None of today's 8 cities needs it; the
catalog will grow in Phase 7.)

EXACTLY ONCE, WITHOUT A SCHEDULE TABLE
  - which trips: live, with a start date between today and the day after
    tomorrow in UTC (the only dates that can be "tomorrow" somewhere on
    Earth), and no trip_reminders row for that date yet. A partial index
    on start_date makes it a small range scan;
  - claim: INSERT the (trip, start date) row with ON CONFLICT DO NOTHING,
    then push, then COMMIT. Two workers (or a run that overlaps the next)
    can't both claim it: the second INSERT waits for the first
    transaction, then sees the conflict;
  - a crash before the COMMIT rolls the claim back: the next run tries
    again ("at least once"). A crash exactly between the push and the
    COMMIT could send it twice: rare, and better than never;
  - after midnight in the city it's no longer due: "starts tomorrow"
    would be wrong on the day itself. A worker that was down all evening
    skips that reminder, on purpose;
  - new dates = a new reminder: the claim is per START DATE, so moving the
    trip to next month reminds again then.

WHO: every live member whose trip_reminders setting is on (viewers too:
they're coming on the trip). iOS has no push: its app schedules the same
reminder as a LOCAL notification from startDate and the city's timeZone.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.domain.trip_days import reminder_due
from app.models import City, Trip, TripMember, TripReminder, TripStop, UserSettings
from app.services.push_delivery import deliver

logger = logging.getLogger(__name__)


@dataclass
class DueReminder:
    trip_id: uuid.UUID
    title: str
    start_date: date
    city_name: str


async def due_reminders(db: AsyncSession, now_utc: datetime) -> list[DueReminder]:
    """The trips whose reminder is due at `now_utc` and hasn't been sent for their start date."""
    utc_today = now_utc.date()
    already_sent = exists().where(TripReminder.trip_id == Trip.id, TripReminder.start_date == Trip.start_date)
    statement = (
        select(Trip.id, Trip.title, Trip.start_date, City.name, City.time_zone)
        .join(City, City.id == Trip.city_id)
        .where(
            Trip.deleted_at.is_(None),
            Trip.start_date.is_not(None),
            # Local "tomorrow" is at most one day either side of UTC's: a
            # range the partial index ix_trips_start_date_live answers.
            Trip.start_date.between(utc_today, utc_today + timedelta(days=2)),
            ~already_sent,
        )
        .order_by(Trip.start_date, Trip.id)
    )
    due = []
    for trip_id, title, start_date, city_name, time_zone in (await db.execute(statement)).all():
        if reminder_due(start_date, time_zone, now_utc):
            due.append(DueReminder(trip_id=trip_id, title=title, start_date=start_date, city_name=city_name))
    return due


def reminder_body(city_name: str, day_one_stops: int) -> str:
    """ "Your trip to Lisbon starts tomorrow · 3 stops planned for day 1" """
    body = f"Your trip to {city_name} starts tomorrow"
    if day_one_stops == 1:
        return body + " · 1 stop planned for day 1"
    if day_one_stops > 1:
        return body + f" · {day_one_stops} stops planned for day 1"
    return body


async def _send_one(db: AsyncSession, sender, reminder: DueReminder, now_utc: datetime) -> int | None:
    """Claim the reminder, then push it to the members who want it. How many were notified; None: not ours."""
    claim = (
        insert(TripReminder)
        .values(trip_id=reminder.trip_id, start_date=reminder.start_date, sent_at=now_utc)
        .on_conflict_do_nothing(index_elements=["trip_id", "start_date"])
        .returning(TripReminder.trip_id)
    )
    if await db.scalar(claim) is None:
        return None  # another run got it first

    day_one_stops = await db.scalar(
        select(func.count())
        .select_from(TripStop)
        .where(TripStop.trip_id == reminder.trip_id, TripStop.deleted_at.is_(None), TripStop.day_index == 1)
    )
    members = await db.scalars(
        select(TripMember.user_id)
        .join(UserSettings, UserSettings.user_id == TripMember.user_id)
        .where(
            TripMember.trip_id == reminder.trip_id,
            TripMember.removed_at.is_(None),
            UserSettings.trip_reminders.is_(True),
        )
        .order_by(TripMember.user_id)
    )
    notified = 0
    for user_id in members.all():
        delivery = await deliver(
            db,
            sender,
            user_id,
            title=reminder.title,
            body=reminder_body(reminder.city_name, day_one_stops),
            data={"type": "TRIP_REMINDER", "tripId": str(reminder.trip_id)},
            collapse_key=f"trip-reminder-{reminder.trip_id}",
        )
        if delivery.sent > 0:
            notified = notified + 1
    return notified


async def send_trip_reminders(ctx: dict) -> str:
    now_utc = clock.utc_now()
    trips = 0
    notified = 0
    async with ctx["sessions"]() as db:
        for reminder in await due_reminders(db, now_utc):
            sent_to = await _send_one(db, ctx["push"], reminder, now_utc)
            # One trip, one transaction: a failure later in the run doesn't
            # undo the reminders already sent.
            await db.commit()
            if sent_to is not None:
                trips = trips + 1
                notified = notified + sent_to
    if trips:
        logger.info("Trip reminders: %s trip(s), %s member(s) notified", trips, notified)
    return f"{trips} trip(s), {notified} member(s) notified"
