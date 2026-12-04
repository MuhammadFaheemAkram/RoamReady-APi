"""
Pushes about shared trips (Phase 4): WHEN they're scheduled (coalescing),
WHAT the job sends, and to WHOM. No Redis and no Firebase: `recorded_jobs`
records the enqueues, `push_sender` records the pushes, and the job runs
directly with `worker_ctx` (what arq would pass it).
"""

import uuid

from sqlalchemy import select

from app.jobs.trip_jobs import send_trip_activity
from app.models import Device
from tests.conftest import API, TestSessionLocal
from tests.sharing_helpers import join, shared_trip
from tests.sync_helpers import add_stop, create_trip, new_id, op, push


async def register_phone(client, token: str) -> None:
    response = await client.put(
        f"{API}/me/devices/{uuid.uuid4()}", json={"platform": "ANDROID", "pushToken": token}
    )
    assert response.status_code == 200, response.text


def trip_jobs(recorded_jobs, trip_id: str) -> list[tuple]:
    found = []
    for job in recorded_jobs.jobs:
        if job[1] == (trip_id,):
            found.append(job)
    return found


# ------------------------------------------------------------- scheduling


async def test_edits_in_one_window_make_one_job_due_at_its_end(user_client, other_client, imported, recorded_jobs, frozen_clock):
    trip_id = await shared_trip(user_client, (other_client, "EDITOR"))
    recorded_jobs.jobs.clear()

    frozen_clock.set("2026-12-04T12:01:00Z")
    await push(other_client, add_stop(new_id(), trip_id, "belem-tower", "V"))
    frozen_clock.set("2026-12-04T12:03:00Z")
    await push(other_client, op("RENAME_TRIP", tripId=trip_id, title="Lisbon!"))
    await push(user_client, add_stop(new_id(), trip_id, "gulbenkian", "W"))

    jobs = trip_jobs(recorded_jobs, trip_id)
    assert len(jobs) == 3  # each push asks...
    assert len({job[2] for job in jobs}) == 1  # ...for the SAME job: Redis keeps one
    assert jobs[0][0] == "send_trip_activity"
    assert jobs[0][3] == 240  # 12:01:00 -> the window ends at 12:05:00
    assert jobs[1][3] == 120

    frozen_clock.set("2026-12-04T12:05:01Z")  # the next window: a new job
    await push(other_client, op("RENAME_TRIP", tripId=trip_id, title="Lisbon!!"))
    assert len({job[2] for job in trip_jobs(recorded_jobs, trip_id)}) == 2


async def test_solo_trips_and_no_changes_schedule_nothing(user_client, other_client, imported, recorded_jobs):
    solo = new_id()
    await push(user_client, create_trip(solo), add_stop(new_id(), solo, "belem-tower", "V"))
    assert recorded_jobs.jobs == []

    shared = await shared_trip(user_client, (other_client, "EDITOR"))
    recorded_jobs.jobs.clear()
    await push(other_client, op("RENAME_TRIP", tripId=shared, title="Lisbon weekend"))  # the same title
    await push(user_client, op("SAVE_PLACE", placeId="belem-tower"))  # not a trip
    assert recorded_jobs.jobs == []


async def test_a_join_is_pushed_at_once(user_client, other_client, imported, recorded_jobs):
    trip_id = await shared_trip(user_client)
    recorded_jobs.jobs.clear()
    await join(user_client, other_client, trip_id)
    [job] = trip_jobs(recorded_jobs, trip_id)
    assert job[2].startswith("trip-activity-now:")
    assert job[3] == 0


async def test_with_redis_down_the_edit_still_succeeds(user_client, other_client, imported, monkeypatch):
    """Best effort: the push is skipped, the edit and its history are not."""
    import app.core.queue as queue_module
    from app.core.config import settings
    from tests.conftest import REAL_ENQUEUE

    trip_id = await shared_trip(user_client, (other_client, "EDITOR"))
    monkeypatch.setattr(queue_module, "enqueue", REAL_ENQUEUE)
    monkeypatch.setattr(queue_module, "_queue", None)
    monkeypatch.setattr(settings, "redis_url", "redis://127.0.0.1:1/14")  # nothing listens there
    results = await push(other_client, op("RENAME_TRIP", tripId=trip_id, title="Still saved"))
    assert results[0]["status"] == "APPLIED"
    assert (await user_client.get(f"{API}/me/trips/{trip_id}")).json()["title"] == "Still saved"


# ------------------------------------------------------------- the job


async def test_one_push_per_member_about_what_others_did(user_client, other_client, third_client, imported, push_sender, worker_ctx):
    trip_id = await shared_trip(user_client, (other_client, "EDITOR"), (third_client, "EDITOR"))
    await register_phone(user_client, "sara-phone-token-0000000000")
    await register_phone(other_client, "omar-phone-token-0000000000")
    await register_phone(third_client, "ali-phone-token-00000000000")
    await send_trip_activity(worker_ctx, trip_id)  # the joins: told, and out of the way
    push_sender.sent.clear()

    stop_id = new_id()
    await push(other_client, add_stop(stop_id, trip_id, "belem-tower", "V"))
    await push(other_client, op("SET_STOP_VISITED", stopId=stop_id, visited=True))
    await push(third_client, op("RENAME_TRIP", tripId=trip_id, title="Lisbon, 3 days"))

    assert await send_trip_activity(worker_ctx, trip_id) == "3 member(s) notified"
    by_token = {}
    for message in push_sender.sent:
        by_token[message.token] = message
    # Sara: everything. Omar: only Ali's rename (not his own edits). Ali: only Omar's two.
    assert by_token["sara-phone-token-0000000000"].body == "Omar Khan and Ali Raza made 3 changes"
    assert by_token["omar-phone-token-0000000000"].body == "Ali Raza renamed the trip to “Lisbon, 3 days”"
    assert by_token["ali-phone-token-00000000000"].body == "Omar Khan made 2 changes"
    message = by_token["sara-phone-token-0000000000"]
    assert message.title == "Lisbon, 3 days"
    assert message.data == {"type": "TRIP_ACTIVITY", "tripId": trip_id}
    assert message.collapse_key == f"trip-{trip_id}"
    assert message.channel_id == "trips"

    # The job running again (a retry, a late duplicate) sends nothing new.
    push_sender.sent.clear()
    assert await send_trip_activity(worker_ctx, trip_id) == "nothing new"
    assert push_sender.sent == []


async def test_a_new_member_is_not_pushed_the_trips_past(user_client, other_client, imported, push_sender, worker_ctx):
    trip_id = await shared_trip(user_client)
    for title in ("One", "Two", "Three"):
        await push(user_client, op("RENAME_TRIP", tripId=trip_id, title=title))
    await register_phone(user_client, "sara-phone-token-0000000000")
    await register_phone(other_client, "omar-phone-token-0000000000")
    await join(user_client, other_client, trip_id)

    await send_trip_activity(worker_ctx, trip_id)
    assert [(message.token[:4], message.body) for message in push_sender.sent] == [
        ("sara", "Omar Khan joined as editor")
    ]


async def test_alerts_off_means_no_push_and_no_backlog(user_client, other_client, imported, push_sender, worker_ctx):
    trip_id = await shared_trip(user_client, (other_client, "EDITOR"))
    await register_phone(user_client, "sara-phone-token-0000000000")
    response = await user_client.patch(f"{API}/settings", json={"collaboratorAlerts": False})
    assert response.json()["collaboratorAlerts"] is False

    await push(other_client, op("RENAME_TRIP", tripId=trip_id, title="Quiet"))
    await send_trip_activity(worker_ctx, trip_id)
    assert push_sender.sent == []

    # Turned back on: only what happens from now on.
    await user_client.patch(f"{API}/settings", json={"collaboratorAlerts": True})
    await push(other_client, op("RENAME_TRIP", tripId=trip_id, title="Loud"))
    await send_trip_activity(worker_ctx, trip_id)
    assert push_sender.bodies() == ["Omar Khan renamed the trip to “Loud”"]


async def test_a_dead_token_is_removed_and_a_removed_member_hears_nothing(
    user_client, other_client, third_client, imported, push_sender, worker_ctx
):
    from tests.sharing_helpers import user_id_of

    trip_id = await shared_trip(user_client, (other_client, "EDITOR"), (third_client, "VIEWER"))
    await register_phone(user_client, "sara-dead-token-00000000000")
    await register_phone(third_client, "ali-phone-token-00000000000")
    push_sender.dead_tokens.add("sara-dead-token-00000000000")
    ali = await user_id_of("ali@example.com")
    await user_client.delete(f"{API}/me/trips/{trip_id}/members/{ali}")
    await push(other_client, op("RENAME_TRIP", tripId=trip_id, title="After Ali"))

    await send_trip_activity(worker_ctx, trip_id)
    assert push_sender.sent == []  # Sara's token is dead; Ali isn't in the trip any more
    async with TestSessionLocal() as session:
        tokens = list(await session.scalars(select(Device.push_token)))
    assert set(tokens) == {"ali-phone-token-00000000000", None}  # the row stays, the dead token goes


async def test_deleting_a_shared_trip_tells_the_others(user_client, other_client, imported, push_sender, worker_ctx):
    trip_id = await shared_trip(user_client, (other_client, "VIEWER"))
    await register_phone(other_client, "omar-phone-token-0000000000")
    await send_trip_activity(worker_ctx, trip_id)
    await push(user_client, op("DELETE_TRIP", tripId=trip_id))
    await send_trip_activity(worker_ctx, trip_id)
    assert push_sender.bodies() == ["Sara Ahmed deleted the trip"]
