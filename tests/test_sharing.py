"""
Shared trips (Phase 4): invites, joining, members and roles, leaving, the
activity list, and what each person's PULL sees.

People: Sara (user_client) owns the trips, Omar (other_client) and Ali
(third_client) are invited.
"""

import asyncio
import hashlib

from sqlalchemy import select

from app.models import TripInvite, TripMember
from tests.conftest import API, TestSessionLocal, warm_up_pool
from tests.sharing_helpers import accept, activity_texts, invite, join, members_of, shared_trip, user_id_of
from tests.sync_helpers import add_stop, apply_changes, create_trip, new_id, op, pull_all, push, statuses

# ------------------------------------------------------------------ invites


async def test_an_invite_shows_its_token_once_and_stores_only_a_hash(user_client, imported):
    trip_id = await shared_trip(user_client)
    created = await invite(user_client, trip_id, role="VIEWER", max_uses=3, days=2)

    assert created["url"] == f"roamready://invite/{created['token']}"
    assert len(created["token"]) == 43  # 32 random bytes, base64url
    assert created["role"] == "VIEWER"
    assert created["maxUses"] == 3
    assert created["uses"] == 0
    assert created["expiresAt"] == "2026-12-06T12:00:30.000Z"  # the frozen clock + 2 days

    async with TestSessionLocal() as session:
        stored = await session.scalar(select(TripInvite))
    assert stored.token_hash == hashlib.sha256(created["token"].encode()).hexdigest()
    assert created["token"] not in stored.token_hash

    listed = (await user_client.get(f"{API}/me/trips/{trip_id}/invites")).json()
    assert len(listed) == 1
    assert "token" not in listed[0]  # the server can't show it again: it doesn't have it


async def test_preview_then_accept(user_client, other_client, imported):
    trip_id = await shared_trip(user_client)
    token = (await invite(user_client, trip_id))["token"]

    preview = await other_client.post(f"{API}/invites/preview", json={"token": token})
    assert preview.status_code == 200
    assert preview.json()["title"] == "Lisbon weekend"
    assert preview.json()["cityName"] == "Lisbon"
    assert preview.json()["invitedBy"] == "Sara Ahmed"
    assert preview.json()["role"] == "EDITOR"
    assert preview.json()["memberCount"] == 1
    assert preview.json()["alreadyMember"] is False

    joined = await accept(other_client, token)
    assert joined.status_code == 200
    assert joined.json() == {"tripId": trip_id, "role": "EDITOR", "alreadyMember": False}
    assert await members_of(user_client, trip_id) == [("Sara Ahmed", "OWNER"), ("Omar Khan", "EDITOR")]

    # The trip is now in Omar's list, with his role.
    trips = (await other_client.get(f"{API}/me/trips")).json()
    assert len(trips) == 1
    assert trips[0]["role"] == "EDITOR"
    assert trips[0]["memberCount"] == 2
    assert trips[0]["ownerId"] == await user_id_of("sara@example.com")


async def test_accepting_twice_or_your_own_link_uses_nothing(user_client, other_client, imported):
    trip_id = await shared_trip(user_client)
    token = (await invite(user_client, trip_id, max_uses=1))["token"]
    assert (await accept(other_client, token)).json()["alreadyMember"] is False
    again = await accept(other_client, token)  # used up now, but Omar is already in: fine
    assert again.status_code == 200
    assert again.json()["alreadyMember"] is True
    own = await accept(user_client, token)
    assert own.json() == {"tripId": trip_id, "role": "OWNER", "alreadyMember": True}


async def test_unusable_invites(user_client, other_client, third_client, imported, frozen_clock):
    trip_id = await shared_trip(user_client)

    unknown = await accept(other_client, "x" * 43)
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "INVITE_NOT_FOUND"

    used_up = (await invite(user_client, trip_id, max_uses=1))["token"]
    await accept(third_client, used_up)
    response = await accept(other_client, used_up)
    assert (response.status_code, response.json()["code"]) == (410, "INVITE_USED_UP")

    revoked = await invite(user_client, trip_id)
    assert (await user_client.delete(f"{API}/me/trips/{trip_id}/invites/{revoked['id']}")).status_code == 204
    assert (await user_client.delete(f"{API}/me/trips/{trip_id}/invites/{revoked['id']}")).status_code == 204
    response = await accept(other_client, revoked["token"])
    assert (response.status_code, response.json()["code"]) == (410, "INVITE_REVOKED")
    response = await other_client.post(f"{API}/invites/preview", json={"token": revoked["token"]})
    assert response.json()["code"] == "INVITE_REVOKED"

    expiring = (await invite(user_client, trip_id, days=1))["token"]
    frozen_clock.set("2026-12-05T12:00:31Z")  # one day and one second later
    response = await accept(other_client, expiring)
    assert (response.status_code, response.json()["code"]) == (410, "INVITE_EXPIRED")

    # Only usable invites are listed (the expiring and revoked ones and the used-up one are not).
    assert (await user_client.get(f"{API}/me/trips/{trip_id}/invites")).json() == []


async def test_an_invite_to_a_deleted_trip(user_client, other_client, imported):
    trip_id = await shared_trip(user_client)
    token = (await invite(user_client, trip_id))["token"]
    await push(user_client, op("DELETE_TRIP", tripId=trip_id))
    response = await accept(other_client, token)
    assert (response.status_code, response.json()["code"]) == (410, "TRIP_DELETED")


async def test_the_token_never_goes_in_a_url(user_client, other_client, imported):
    trip_id = await shared_trip(user_client)
    token = (await invite(user_client, trip_id))["token"]
    # The plan's first sketch: POST /invites/{token}/accept. It doesn't exist.
    assert (await other_client.post(f"{API}/invites/{token}/accept")).status_code in (404, 405)
    response = await other_client.post(f"{API}/invites/accept", json={"token": "short"})
    assert response.status_code == 422
    assert response.headers["cache-control"] == "private, no-store"


async def test_limits(user_client, other_client, imported, monkeypatch):
    import app.services.sharing_service as sharing

    trip_id = await shared_trip(user_client)
    monkeypatch.setattr(sharing, "MAX_LIVE_INVITES_PER_TRIP", 2)
    await invite(user_client, trip_id)
    token = (await invite(user_client, trip_id))["token"]
    response = await user_client.post(f"{API}/me/trips/{trip_id}/invites", json={})
    assert (response.status_code, response.json()["code"]) == (409, "TOO_MANY_INVITES")

    monkeypatch.setattr(sharing, "MAX_MEMBERS_PER_TRIP", 1)  # just Sara
    response = await accept(other_client, token)
    assert (response.status_code, response.json()["code"]) == (409, "TRIP_MEMBERS_FULL")

    response = await user_client.post(f"{API}/me/trips/{trip_id}/invites", json={"role": "OWNER"})
    assert response.status_code == 422  # an invite can't make someone the owner


async def test_the_last_use_of_an_invite_goes_to_one_person(user_client, other_client, third_client, imported):
    """Two people tap a 1-use link at the same moment: the trip lock lets exactly one in."""
    await warm_up_pool(6)
    trip_id = await shared_trip(user_client)
    token = (await invite(user_client, trip_id, max_uses=1))["token"]

    first, second = await asyncio.gather(accept(other_client, token), accept(third_client, token))
    codes = sorted([first.status_code, second.status_code])
    assert codes == [200, 410]
    assert len(await members_of(user_client, trip_id)) == 2
    async with TestSessionLocal() as session:
        stored = await session.scalar(select(TripInvite))
    assert stored.uses == 1


# ------------------------------------------------------------------ members


async def test_roles_hand_over_remove_and_leave(user_client, other_client, third_client, imported, frozen_clock):
    trip_id = await shared_trip(user_client)
    frozen_clock.set("2026-12-04T13:00:00Z")
    await join(user_client, other_client, trip_id, "EDITOR")
    frozen_clock.set("2026-12-04T14:00:00Z")
    await join(user_client, third_client, trip_id, "VIEWER")
    omar = await user_id_of("omar@example.com")
    ali = await user_id_of("ali@example.com")
    sara = await user_id_of("sara@example.com")

    response = await user_client.patch(f"{API}/me/trips/{trip_id}/members/{ali}", json={"role": "EDITOR"})
    assert response.status_code == 200
    assert response.json()["role"] == "EDITOR"

    # The owner can't demote herself: she hands the trip over instead.
    response = await user_client.patch(f"{API}/me/trips/{trip_id}/members/{sara}", json={"role": "EDITOR"})
    assert response.status_code == 409
    response = await user_client.patch(f"{API}/me/trips/{trip_id}/members/{omar}", json={"role": "OWNER"})
    assert response.status_code == 200
    assert await members_of(user_client, trip_id) == [
        ("Omar Khan", "OWNER"),
        ("Sara Ahmed", "EDITOR"),
        ("Ali Raza", "EDITOR"),
    ]
    trip = (await other_client.get(f"{API}/me/trips/{trip_id}")).json()
    assert trip["ownerId"] == omar
    assert trip["role"] == "OWNER"

    # Omar (the owner now) removes Ali; Sara leaves.
    assert (await other_client.delete(f"{API}/me/trips/{trip_id}/members/{ali}")).status_code == 204
    assert (await third_client.get(f"{API}/me/trips/{trip_id}")).status_code == 404
    assert (await user_client.post(f"{API}/me/trips/{trip_id}/leave")).status_code == 204
    assert await members_of(other_client, trip_id) == [("Omar Khan", "OWNER")]

    response = await other_client.post(f"{API}/me/trips/{trip_id}/leave")
    assert (response.status_code, response.json()["code"]) == (409, "OWNER_CANNOT_LEAVE")
    response = await other_client.delete(f"{API}/me/trips/{trip_id}/members/{omar}")
    assert (response.status_code, response.json()["code"]) == (409, "OWNER_CANNOT_LEAVE")
    response = await other_client.delete(f"{API}/me/trips/{trip_id}/members/{ali}")
    assert (response.status_code, response.json()["code"]) == (404, "MEMBER_NOT_FOUND")


async def test_coming_back_after_leaving_reuses_the_row(user_client, other_client, imported):
    trip_id = await shared_trip(user_client, (other_client, "VIEWER"))
    await other_client.post(f"{API}/me/trips/{trip_id}/leave")
    await join(user_client, other_client, trip_id, role="EDITOR")
    async with TestSessionLocal() as session:
        rows = (await session.scalars(select(TripMember).where(TripMember.trip_id == trip_id))).all()
    assert len(rows) == 2
    assert await members_of(other_client, trip_id) == [("Sara Ahmed", "OWNER"), ("Omar Khan", "EDITOR")]


async def test_one_owner_per_trip_is_enforced_by_the_database(user_client, other_client, imported):
    from sqlalchemy import update
    from sqlalchemy.exc import IntegrityError

    trip_id = await shared_trip(user_client, (other_client, "EDITOR"))
    omar = await user_id_of("omar@example.com")
    async with TestSessionLocal() as session:
        try:
            await session.execute(
                update(TripMember)
                .where(TripMember.trip_id == trip_id, TripMember.user_id == omar)
                .values(role="OWNER")
            )
            await session.commit()
            raised = False
        except IntegrityError as error:
            raised = "uq_trip_members_one_owner" in str(error)
    assert raised


# ------------------------------------------------------------------ activity


async def test_the_activity_list(user_client, other_client, imported):
    trip_id = await shared_trip(user_client, (other_client, "EDITOR"))
    stop_id = new_id()
    await push(other_client, add_stop(stop_id, trip_id, "belem-tower", "V"))
    await push(other_client, op("SET_STOP_VISITED", stopId=stop_id, visited=True))
    await push(other_client, op("SET_STOP_VISITED", stopId=stop_id, visited=True))  # no change: no line
    await push(user_client, op("RENAME_TRIP", tripId=trip_id, title="Lisbon, 3 days"))
    await push(user_client, op("REMOVE_STOP", stopId=stop_id))

    assert await activity_texts(other_client, trip_id) == [
        "Sara Ahmed removed Belém Tower",
        "Sara Ahmed renamed the trip to “Lisbon, 3 days”",
        "Omar Khan visited Belém Tower",
        "Omar Khan added Belém Tower",
        "Omar Khan joined as editor",
        "Sara Ahmed created the trip",
    ]


async def test_activity_pages_with_a_keyset(user_client, imported):
    trip_id = await shared_trip(user_client)
    for title in ("A", "B", "C", "D"):
        await push(user_client, op("RENAME_TRIP", tripId=trip_id, title=title))
    page = (await user_client.get(f"{API}/me/trips/{trip_id}/activity", params={"limit": 2})).json()
    assert [item["data"]["title"] for item in page["items"]] == ["D", "C"]
    page = (
        await user_client.get(f"{API}/me/trips/{trip_id}/activity", params={"limit": 2, "before": page["nextBefore"]})
    ).json()
    assert [item["data"]["title"] for item in page["items"]] == ["B", "A"]
    page = (
        await user_client.get(f"{API}/me/trips/{trip_id}/activity", params={"limit": 2, "before": page["nextBefore"]})
    ).json()
    assert [item["kind"] for item in page["items"]] == ["TRIP_CREATED"]
    assert page["nextBefore"] is None


async def test_a_rejected_operation_leaves_no_history(user_client, other_client, imported):
    trip_id = await shared_trip(user_client, (other_client, "VIEWER"))
    results = await push(other_client, op("RENAME_TRIP", tripId=trip_id, title="Mine now"))
    assert statuses(results) == ["INSUFFICIENT_ROLE"]
    assert await activity_texts(user_client, trip_id) == ["Omar Khan joined as viewer", "Sara Ahmed created the trip"]


# ------------------------------------------------------------- what the pull sees


async def test_joining_brings_the_whole_trip_in_one_pull(user_client, other_client, imported):
    trip_id = new_id()
    first_stop = new_id()
    await push(
        user_client,
        create_trip(trip_id),
        add_stop(first_stop, trip_id, "belem-tower", "V"),
        add_stop(new_id(), trip_id, "gulbenkian", "W"),
    )
    # Omar has synced before (his cursor is AFTER Sara's trip was created).
    _, omar_cursor = await pull_all(other_client)

    await join(user_client, other_client, trip_id, role="VIEWER")
    changes, omar_cursor = await pull_all(other_client, omar_cursor)
    local = apply_changes({}, changes)
    assert local[("TRIP", trip_id)]["role"] == "VIEWER"
    stops = []
    members = []
    for (entity, _), record in local.items():
        if entity == "STOP":
            stops.append(record["placeId"])
        if entity == "MEMBER":
            members.append((record["name"], record["role"]))
    assert sorted(stops) == ["belem-tower", "gulbenkian"]
    assert sorted(members) == [("Omar Khan", "VIEWER"), ("Sara Ahmed", "OWNER")]
    # The trip comes FIRST in the pull: the phone's stops and members point at it.
    assert changes[0]["entity"] == "TRIP"

    # From now on he gets Sara's edits like his own.
    await push(user_client, op("SET_STOP_VISITED", stopId=first_stop, visited=True))
    changes, _ = await pull_all(other_client, omar_cursor)
    assert [(change["entity"], change["record"]["visited"]) for change in changes] == [("STOP", True)]


async def test_removal_takes_the_trip_off_the_removed_persons_phone(user_client, other_client, imported):
    trip_id = await shared_trip(user_client, (other_client, "EDITOR"))
    await push(other_client, add_stop(new_id(), trip_id, "belem-tower", "V"))
    omar_local: dict = {}
    changes, omar_cursor = await pull_all(other_client)
    apply_changes(omar_local, changes)
    assert ("TRIP", trip_id) in omar_local
    _, sara_cursor = await pull_all(user_client)

    omar = await user_id_of("omar@example.com")
    await user_client.delete(f"{API}/me/trips/{trip_id}/members/{omar}")

    changes, _ = await pull_all(other_client, omar_cursor)
    assert [(change["entity"], change["id"], change["deleted"]) for change in changes] == [("TRIP", trip_id, True)]
    apply_changes(omar_local, changes)
    assert omar_local == {}  # the trip, its stop and its members: all gone

    # Sara's phone hears that Omar left the member list.
    changes, _ = await pull_all(user_client, sara_cursor)
    assert [(change["entity"], change["id"], change["deleted"]) for change in changes] == [
        ("MEMBER", f"{trip_id}:{omar}", True)
    ]

    # And a brand-new phone of Omar's never sees the trip.
    everything, _ = await pull_all(other_client)
    assert apply_changes({}, everything) == {}


async def test_a_new_role_reaches_the_members_phones(user_client, other_client, imported):
    trip_id = await shared_trip(user_client, (other_client, "EDITOR"))
    _, omar_cursor = await pull_all(other_client)
    omar = await user_id_of("omar@example.com")
    await user_client.patch(f"{API}/me/trips/{trip_id}/members/{omar}", json={"role": "VIEWER"})

    changes, _ = await pull_all(other_client, omar_cursor)
    local = apply_changes({}, changes)
    assert local[("MEMBER", f"{trip_id}:{omar}")]["role"] == "VIEWER"
    assert local[("TRIP", trip_id)]["role"] == "VIEWER"  # the app hides the edit buttons


async def test_a_deleted_shared_trip_reaches_every_member(user_client, other_client, imported):
    trip_id = await shared_trip(user_client, (other_client, "VIEWER"))
    omar_local: dict = {}
    changes, omar_cursor = await pull_all(other_client)
    apply_changes(omar_local, changes)

    await push(user_client, op("DELETE_TRIP", tripId=trip_id))
    changes, _ = await pull_all(other_client, omar_cursor)
    apply_changes(omar_local, changes)
    assert omar_local == {}
    assert (await other_client.get(f"{API}/me/trips")).json() == []


async def test_invite_routes_are_private_and_need_a_login(client, user_client, imported):
    response = await client.post(f"{API}/invites/accept", json={"token": "x" * 43})
    assert response.status_code == 401
    response = await user_client.post(f"{API}/invites/preview", json={"token": "x" * 43})
    assert response.headers["cache-control"] == "private, no-store"


async def test_an_old_cursor_still_works_after_someone_joins(user_client, other_client, imported):
    """The page size limits LOG ROWS; a join adds the trip's rows to the page it lands in. Nothing is lost."""
    trip_id = new_id()
    operations = [create_trip(trip_id)]
    places = ["belem-tower", "gulbenkian", "time-out-market"]
    keys = ["V", "W", "X"]
    for index in range(3):
        operations.append(add_stop(new_id(), trip_id, places[index], keys[index]))
    await push(user_client, *operations)
    await join(user_client, other_client, trip_id)

    big, _ = await pull_all(other_client, limit=200)
    small, _ = await pull_all(other_client, limit=1)
    assert apply_changes({}, small) == apply_changes({}, big)
    assert len(apply_changes({}, big)) == 1 + 3 + 2  # the trip, 3 stops, 2 members
