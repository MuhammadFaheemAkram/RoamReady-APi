"""
POST /me/deletion (Phase 4): the account goes at once, and its SHARED trips
are handed over (or deleted) so nobody else loses their plans silently.
"""

from sqlalchemy import func, select

from app.models import ChangeLog, Device, SavedPlace, Trip, TripActivity, TripStop, User
from tests.conftest import API, TEST_PASSWORD, TestSessionLocal
from tests.sharing_helpers import activity_texts, join, members_of, shared_trip, user_id_of
from tests.sync_helpers import add_stop, apply_changes, create_trip, new_id, op, pull_all, push


async def delete_me(client, password: str = TEST_PASSWORD):
    return await client.post(f"{API}/me/deletion", json={"password": password})


async def count(model, *conditions) -> int:
    async with TestSessionLocal() as session:
        return await session.scalar(select(func.count()).select_from(model).where(*conditions))


async def test_a_wrong_password_deletes_nothing(user_client, imported):
    response = await delete_me(user_client, "not-my-password")
    assert (response.status_code, response.json()["code"]) == (422, "WRONG_PASSWORD")
    assert (await user_client.get(f"{API}/me")).status_code == 200


async def test_the_account_and_its_own_data_are_gone(client, user_client, imported):
    trip_id = new_id()
    await user_client.put(f"{API}/me/devices/{new_id()}", json={"platform": "IOS"})
    await push(
        user_client,
        op("SAVE_PLACE", placeId="belem-tower"),
        create_trip(trip_id),
        add_stop(new_id(), trip_id, "belem-tower", "V"),
    )
    assert (await delete_me(user_client)).status_code == 204

    assert (await user_client.get(f"{API}/me")).status_code == 401  # the token no longer opens anything
    login = await client.post(f"{API}/auth/login", data={"username": "sara@example.com", "password": TEST_PASSWORD})
    assert login.status_code == 401
    for model in (User, Device, SavedPlace, Trip, TripStop, ChangeLog, TripActivity):
        assert await count(model) == 0, model.__name__


async def test_a_shared_trip_passes_to_the_longest_standing_editor(
    user_client, other_client, third_client, imported, frozen_clock
):
    trip_id = await shared_trip(user_client)
    stop_id = new_id()
    await push(user_client, add_stop(stop_id, trip_id, "belem-tower", "V"))
    frozen_clock.set("2026-12-04T13:00:00Z")
    await join(user_client, third_client, trip_id, "VIEWER")  # Ali: earliest, but only a viewer
    frozen_clock.set("2026-12-04T14:00:00Z")
    await join(user_client, other_client, trip_id, "EDITOR")  # Omar: the only editor
    _, omar_cursor = await pull_all(other_client)
    omar_local = apply_changes({}, (await pull_all(other_client))[0])

    assert (await delete_me(user_client)).status_code == 204

    assert await members_of(other_client, trip_id) == [("Omar Khan", "OWNER"), ("Ali Raza", "VIEWER")]
    trip = (await other_client.get(f"{API}/me/trips/{trip_id}")).json()
    assert trip["ownerId"] == await user_id_of("omar@example.com")
    assert [stop["id"] for stop in trip["stops"]] == [stop_id]  # Sara's stop stays in the trip
    assert (await activity_texts(other_client, trip_id))[0] == (
        "Omar Khan is now the owner (the previous owner deleted their account)"
    )
    assert "A former member added Belém Tower" in await activity_texts(other_client, trip_id)

    # Omar's phone: he's the owner now, and Sara is gone from the member list.
    changes, _ = await pull_all(other_client, omar_cursor)
    apply_changes(omar_local, changes)
    assert omar_local[("TRIP", trip_id)]["role"] == "OWNER"
    names = []
    for (entity, _), record in omar_local.items():
        if entity == "MEMBER":
            names.append(record["name"])
    assert sorted(names) == ["Ali Raza", "Omar Khan"]


async def test_with_only_viewers_the_trip_is_deleted_and_they_are_told(user_client, other_client, imported):
    trip_id = await shared_trip(user_client, (other_client, "VIEWER"))
    await push(user_client, add_stop(new_id(), trip_id, "belem-tower", "V"))
    changes, omar_cursor = await pull_all(other_client)
    omar_local = apply_changes({}, changes)
    assert ("TRIP", trip_id) in omar_local

    assert (await delete_me(user_client)).status_code == 204

    assert await count(Trip) == 0
    changes, _ = await pull_all(other_client, omar_cursor)
    assert [(change["entity"], change["id"], change["deleted"]) for change in changes] == [("TRIP", trip_id, True)]
    assert apply_changes(omar_local, changes) == {}


async def test_in_trips_you_were_invited_to_you_leave(user_client, other_client, imported):
    trip_id = await shared_trip(user_client, (other_client, "EDITOR"))
    await push(other_client, add_stop(new_id(), trip_id, "gulbenkian", "V"))
    _, sara_cursor = await pull_all(user_client)

    assert (await delete_me(other_client)).status_code == 204

    assert await members_of(user_client, trip_id) == [("Sara Ahmed", "OWNER")]
    assert (await activity_texts(user_client, trip_id))[0] == "A former member deleted their account and left"
    changes, _ = await pull_all(user_client, sara_cursor)
    # Omar's membership is gone. His stop comes again too: its added_by
    # became NULL (an UPDATE, so the trigger logged it). Harmless: same record.
    assert [(change["entity"], change["deleted"]) for change in changes] == [("MEMBER", True), ("STOP", False)]
    trip = (await user_client.get(f"{API}/me/trips/{trip_id}")).json()
    assert len(trip["stops"]) == 1  # Omar's stop stays: it's part of Sara's plan


async def test_deletion_is_rate_limited_like_a_login(user_client, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "login_limit_per_email_per_minute", 2)
    statuses = []
    for _ in range(3):
        statuses.append((await delete_me(user_client, "wrong-password")).status_code)
    assert statuses == [422, 422, 429]
