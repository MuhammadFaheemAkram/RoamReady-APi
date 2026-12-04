"""
"Your trip starts tomorrow" (Phase 5): the cron job, run directly with
`worker_ctx` and a frozen clock. 18:00 in the CITY, the day before; once
per start date; only to members who want it.
"""

import uuid

from app.jobs.reminder_jobs import reminder_body, send_trip_reminders
from tests.conftest import API
from tests.sharing_helpers import join
from tests.sync_helpers import add_stop, create_trip, new_id, op, push, statuses


async def register_phone(client, token: str) -> None:
    response = await client.put(f"{API}/me/devices/{uuid.uuid4()}", json={"platform": "ANDROID", "pushToken": token})
    assert response.status_code == 200, response.text


async def dated_trip(client, city_id="lisbon", start="2027-05-12", end="2027-05-14", title="Lisbon weekend") -> str:
    trip_id = new_id()
    results = await push(
        client,
        create_trip(trip_id, city_id=city_id, title=title),
        op("SET_TRIP_DATES", tripId=trip_id, startDate=start, endDate=end),
    )
    assert statuses(results) == ["APPLIED", "APPLIED"]
    return trip_id


async def test_sent_at_18_00_lisbon_time_the_day_before(user_client, imported, frozen_clock, worker_ctx, push_sender):
    await register_phone(user_client, "sara-phone-token-0000000")
    trip_id = await dated_trip(user_client)

    frozen_clock.set("2027-05-11T16:59:00Z")  # 17:59 in Lisbon (summer time, UTC+1)
    assert await send_trip_reminders(worker_ctx) == "0 trip(s), 0 member(s) notified"

    frozen_clock.set("2027-05-11T17:00:00Z")  # 18:00 in Lisbon
    assert await send_trip_reminders(worker_ctx) == "1 trip(s), 1 member(s) notified"
    message = push_sender.sent[0]
    assert message.title == "Lisbon weekend"
    assert message.body == "Your trip to Lisbon starts tomorrow"
    assert message.data == {"type": "TRIP_REMINDER", "tripId": trip_id}

    # The next runs (every 15 minutes) don't send it again.
    frozen_clock.set("2027-05-11T17:15:00Z")
    assert await send_trip_reminders(worker_ctx) == "0 trip(s), 0 member(s) notified"
    assert len(push_sender.sent) == 1


async def test_tokyo_is_reminded_at_its_own_18_00(user_client, imported, frozen_clock, worker_ctx, push_sender):
    await register_phone(user_client, "sara-phone-token-0000000")
    await dated_trip(user_client, city_id="tokyo", title="Tokyo")
    await dated_trip(user_client)  # Lisbon, same dates

    frozen_clock.set("2027-05-11T09:00:00Z")  # 18:00 in Tokyo, 10:00 in Lisbon
    await send_trip_reminders(worker_ctx)
    assert [message.title for message in push_sender.sent] == ["Tokyo"]


async def test_too_late_once_the_trip_has_started(user_client, imported, frozen_clock, worker_ctx, push_sender):
    await register_phone(user_client, "sara-phone-token-0000000")
    await dated_trip(user_client)
    frozen_clock.set("2027-05-11T23:05:00Z")  # 00:05 on 12 May in Lisbon: the worker was down all evening
    await send_trip_reminders(worker_ctx)
    assert push_sender.sent == []


async def test_every_member_who_wants_it(user_client, other_client, third_client, imported, frozen_clock, worker_ctx, push_sender):
    trip_id = await dated_trip(user_client)
    await join(user_client, other_client, trip_id, "VIEWER")
    await join(user_client, third_client, trip_id, "EDITOR")
    await register_phone(user_client, "sara-phone-token-0000000")
    await register_phone(other_client, "omar-phone-token-0000000")
    await register_phone(third_client, "ali-phone-token-00000000")
    response = await third_client.patch(f"{API}/settings", json={"tripReminders": False})
    assert response.json()["tripReminders"] is False

    frozen_clock.set("2027-05-11T17:00:00Z")
    await send_trip_reminders(worker_ctx)
    assert sorted(message.token for message in push_sender.sent) == ["omar-phone-token-0000000", "sara-phone-token-0000000"]


async def test_day_one_stops_in_the_message(user_client, imported, frozen_clock, worker_ctx, push_sender):
    await register_phone(user_client, "sara-phone-token-0000000")
    trip_id = await dated_trip(user_client)
    stops = [new_id(), new_id()]
    await push(
        user_client,
        add_stop(stops[0], trip_id, "belem-tower", "F"),
        add_stop(stops[1], trip_id, "gulbenkian", "V"),
        op("SET_STOP_DAY", stopId=stops[0], dayIndex=1),
        op("SET_STOP_DAY", stopId=stops[1], dayIndex=1),
    )
    frozen_clock.set("2027-05-11T17:00:00Z")
    await send_trip_reminders(worker_ctx)
    assert push_sender.bodies() == ["Your trip to Lisbon starts tomorrow · 2 stops planned for day 1"]


def test_reminder_body():
    assert reminder_body("Lisbon", 0) == "Your trip to Lisbon starts tomorrow"
    assert reminder_body("Lisbon", 1) == "Your trip to Lisbon starts tomorrow · 1 stop planned for day 1"


async def test_new_dates_get_a_new_reminder(user_client, imported, frozen_clock, worker_ctx, push_sender):
    await register_phone(user_client, "sara-phone-token-0000000")
    trip_id = await dated_trip(user_client)
    frozen_clock.set("2027-05-11T17:00:00Z")
    await send_trip_reminders(worker_ctx)

    # Postponed by a month: reminded again the evening before the new date.
    await push(user_client, op("SET_TRIP_DATES", tripId=trip_id, startDate="2027-06-12", endDate="2027-06-14"))
    frozen_clock.set("2027-06-11T17:00:00Z")
    await send_trip_reminders(worker_ctx)
    assert len(push_sender.sent) == 2


async def test_no_reminder_for_deleted_or_undated_trips(user_client, imported, frozen_clock, worker_ctx, push_sender):
    await register_phone(user_client, "sara-phone-token-0000000")
    deleted = await dated_trip(user_client)
    await push(user_client, op("DELETE_TRIP", tripId=deleted))
    await push(user_client, create_trip(new_id()))  # no dates at all
    frozen_clock.set("2027-05-11T17:00:00Z")
    assert await send_trip_reminders(worker_ctx) == "0 trip(s), 0 member(s) notified"


async def test_two_workers_at_once_send_it_once(user_client, imported, frozen_clock, worker_ctx, push_sender):
    """Two runs at the same moment (two worker processes): the claim lets only one push."""
    import asyncio

    await register_phone(user_client, "sara-phone-token-0000000")
    await dated_trip(user_client)
    frozen_clock.set("2027-05-11T17:00:00Z")
    await asyncio.gather(send_trip_reminders(worker_ctx), send_trip_reminders(worker_ctx))
    assert len(push_sender.sent) == 1
