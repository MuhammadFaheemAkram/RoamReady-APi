"""
POST /me/sync/push: applying offline operations, one at a time, with
reasons for the ones that are refused, safe to retry, and safe when two
phones push at the same moment.
"""

import asyncio

import pytest
from sqlalchemy import func, select, text

from app.models import ChangeLog, SavedPlace, Trip, TripStop
from app.services import sync_push
from tests.conftest import API, TestSessionLocal, import_catalog, real_content, warm_up_pool
from tests.sync_helpers import add_stop, create_trip, new_id, op, push, statuses
from tests.test_catalog_import import drop_place


async def get_trip(client, trip_id: str) -> dict:
    response = await client.get(f"{API}/me/trips/{trip_id}")
    assert response.status_code == 200, response.text
    return response.json()


def stop_place_ids(trip: dict) -> list[str]:
    ids = []
    for stop in trip["stops"]:
        ids.append(stop["placeId"])
    return ids


async def count(model) -> int:
    async with TestSessionLocal() as session:
        return await session.scalar(select(func.count()).select_from(model))


# ------------------------------------------------------------- the happy path


async def test_a_trip_built_offline_arrives_in_one_push(user_client, imported):
    trip_id = new_id()
    belem = new_id()
    market = new_id()
    results = await push(
        user_client,
        create_trip(trip_id),
        add_stop(belem, trip_id, "belem-tower", "V"),
        add_stop(market, trip_id, "time-out-market", "W"),
        op("SET_STOP_VISITED", stopId=belem, visited=True),
        op("MOVE_STOP", stopId=market, sortKey="F"),  # the market first
        op("RENAME_TRIP", tripId=trip_id, title="  Lisbon, day one  "),
    )
    assert statuses(results) == ["APPLIED"] * 6
    assert results[0]["reason"] is None

    trip = await get_trip(user_client, trip_id)
    assert trip["title"] == "Lisbon, day one"  # trimmed
    assert trip["cityId"] == "lisbon"
    assert stop_place_ids(trip) == ["time-out-market", "belem-tower"]
    belem_stop = trip["stops"][1]
    assert belem_stop["visited"] is True
    # The snapshot: the catalog's data, copied.
    assert belem_stop["name"] == "Belém Tower"
    assert belem_stop["category"] == "LANDMARK"
    assert belem_stop["latitude"] == 38.6916


async def test_save_and_unsave_places(user_client, imported):
    results = await push(
        user_client,
        op("SAVE_PLACE", placeId="belem-tower"),
        op("SAVE_PLACE", placeId="paris-eiffel"),
        op("UNSAVE_PLACE", placeId="belem-tower"),
    )
    assert statuses(results) == ["APPLIED"] * 3
    saved = (await user_client.get(f"{API}/me/saved-places")).json()
    assert len(saved) == 1
    assert saved[0]["placeId"] == "paris-eiffel"
    assert saved[0]["cityName"] == "Paris"


async def test_saving_again_brings_back_the_same_row(user_client, imported):
    await push(user_client, op("SAVE_PLACE", placeId="belem-tower"), op("UNSAVE_PLACE", placeId="belem-tower"))
    await push(user_client, op("SAVE_PLACE", placeId="belem-tower"))
    assert await count(SavedPlace) == 1
    assert len((await user_client.get(f"{API}/me/saved-places")).json()) == 1


# --------------------------------------------------- "already done" is APPLIED


async def test_wanting_a_state_you_already_have_is_applied(user_client, imported):
    trip_id = new_id()
    stop_id = new_id()
    await push(user_client, create_trip(trip_id), add_stop(stop_id, trip_id, "belem-tower", "V"))
    results = await push(
        user_client,
        op("UNSAVE_PLACE", placeId="gulbenkian"),  # never saved
        op("REMOVE_STOP", stopId=stop_id),
        op("REMOVE_STOP", stopId=stop_id),  # removed already
        op("DELETE_TRIP", tripId=trip_id),
        op("DELETE_TRIP", tripId=trip_id),  # deleted already
    )
    assert statuses(results) == ["APPLIED"] * 5


async def test_creating_the_same_trip_twice_is_fine(user_client, imported):
    # The app lost the answer and queued the create again with a NEW opId.
    trip_id = new_id()
    first = await push(user_client, create_trip(trip_id))
    second = await push(user_client, create_trip(trip_id))
    assert statuses(first + second) == ["APPLIED", "APPLIED"]
    assert await count(Trip) == 1


# --------------------------------------------------------------- rejections


async def test_rules_reject_one_operation_and_keep_the_others(user_client, imported):
    trip_id = new_id()
    results = await push(
        user_client,
        create_trip(trip_id),
        add_stop(new_id(), trip_id, "paris-eiffel", "V"),  # Paris, in a Lisbon trip
        add_stop(new_id(), trip_id, "belem-tower", "W"),
        add_stop(new_id(), trip_id, "belem-tower", "X"),  # twice
        add_stop(new_id(), trip_id, "atlantis", "Y"),
        create_trip(new_id(), city_id="atlantis"),
        op("RENAME_TRIP", tripId=new_id(), title="Nope"),
        op("SET_STOP_VISITED", stopId=new_id(), visited=True),
    )
    assert statuses(results) == [
        "APPLIED",
        "PLACE_IN_OTHER_CITY",
        "APPLIED",
        "DUPLICATE_PLACE",
        "PLACE_NOT_FOUND",
        "CITY_NOT_FOUND",
        "TRIP_NOT_FOUND",
        "STOP_NOT_FOUND",
    ]
    assert results[1]["message"] == "Eiffel Tower is in Paris, not in this trip's city."
    # The rejected ones changed nothing; the applied ones are all there.
    assert stop_place_ids(await get_trip(user_client, trip_id)) == ["belem-tower"]


async def test_someone_elses_trip_doesnt_exist_for_you(user_client, other_client, imported):
    trip_id = new_id()
    stop_id = new_id()
    await push(user_client, create_trip(trip_id), add_stop(stop_id, trip_id, "belem-tower", "V"))

    results = await push(
        other_client,
        op("RENAME_TRIP", tripId=trip_id, title="Mine now"),
        op("DELETE_TRIP", tripId=trip_id),
        add_stop(new_id(), trip_id, "gulbenkian", "W"),
        op("SET_STOP_VISITED", stopId=stop_id, visited=True),
        op("REMOVE_STOP", stopId=stop_id),
        create_trip(trip_id),  # the same id: taken
    )
    assert statuses(results) == [
        "TRIP_NOT_FOUND",
        "TRIP_NOT_FOUND",
        "TRIP_NOT_FOUND",
        "STOP_NOT_FOUND",
        "STOP_NOT_FOUND",
        "TRIP_ID_TAKEN",
    ]
    assert (await other_client.get(f"{API}/me/trips/{trip_id}")).status_code == 404
    assert (await get_trip(user_client, trip_id))["title"] == "Lisbon weekend"


async def test_deleting_wins_over_later_edits(user_client, imported):
    # Phone A deleted the trip; phone B, offline, kept editing it.
    trip_id = new_id()
    stop_id = new_id()
    await push(user_client, create_trip(trip_id), add_stop(stop_id, trip_id, "belem-tower", "V"))
    await push(user_client, op("DELETE_TRIP", tripId=trip_id))
    results = await push(
        user_client,
        op("RENAME_TRIP", tripId=trip_id, title="Too late"),
        op("SET_STOP_VISITED", stopId=stop_id, visited=True),
        op("MOVE_STOP", stopId=stop_id, sortKey="A"),
        add_stop(new_id(), trip_id, "gulbenkian", "W"),
    )
    assert statuses(results) == ["TRIP_NOT_FOUND", "STOP_NOT_FOUND", "STOP_NOT_FOUND", "TRIP_NOT_FOUND"]


async def test_a_removed_stop_rejects_edits_but_the_place_can_be_added_again(user_client, imported):
    trip_id = new_id()
    stop_id = new_id()
    await push(user_client, create_trip(trip_id), add_stop(stop_id, trip_id, "belem-tower", "V"))
    results = await push(
        user_client,
        op("REMOVE_STOP", stopId=stop_id),
        op("SET_STOP_VISITED", stopId=stop_id, visited=True),
        add_stop(new_id(), trip_id, "belem-tower", "W"),  # the partial unique index allows it
        add_stop(stop_id, trip_id, "gulbenkian", "X"),  # a used stop id
    )
    assert statuses(results) == ["APPLIED", "STOP_NOT_FOUND", "APPLIED", "STOP_ID_TAKEN"]


async def test_retired_places_cant_be_added_but_trips_keep_their_snapshot(user_client, imported):
    trip_id = new_id()
    await push(user_client, create_trip(trip_id), add_stop(new_id(), trip_id, "belem-tower", "V"))
    await import_catalog(drop_place(real_content(), "lisbon", "belem-tower"))  # retired

    results = await push(user_client, op("SAVE_PLACE", placeId="belem-tower"))
    assert statuses(results) == ["PLACE_NOT_FOUND"]
    trip = await get_trip(user_client, trip_id)
    assert trip["stops"][0]["name"] == "Belém Tower"  # still in the plan


async def test_limits(user_client, imported, monkeypatch):
    monkeypatch.setattr(sync_push, "MAX_STOPS_PER_TRIP", 2)
    monkeypatch.setattr(sync_push, "MAX_LIVE_TRIPS", 1)
    monkeypatch.setattr(sync_push, "MAX_SAVED_PLACES", 1)
    trip_id = new_id()
    results = await push(
        user_client,
        create_trip(trip_id),
        create_trip(new_id()),
        add_stop(new_id(), trip_id, "belem-tower", "V"),
        add_stop(new_id(), trip_id, "gulbenkian", "W"),
        add_stop(new_id(), trip_id, "time-out-market", "X"),
        op("SAVE_PLACE", placeId="belem-tower"),
        op("SAVE_PLACE", placeId="gulbenkian"),
    )
    assert statuses(results) == [
        "APPLIED",
        "TOO_MANY_TRIPS",
        "APPLIED",
        "APPLIED",
        "TRIP_FULL",
        "APPLIED",
        "TOO_MANY_SAVED_PLACES",
    ]


# -------------------------------------------------------------- idempotency


async def test_a_retried_push_gets_the_same_answers_and_changes_nothing(user_client, imported):
    trip_id = new_id()
    operations = [
        create_trip(trip_id),
        add_stop(new_id(), trip_id, "belem-tower", "V"),
        add_stop(new_id(), trip_id, "paris-eiffel", "W"),  # rejected
        op("SAVE_PLACE", placeId="gulbenkian"),
    ]
    first = await push(user_client, *operations)
    log_rows = await count(ChangeLog)

    second = await push(user_client, *operations)
    assert second == first  # the REJECTED one too, with its reason
    assert await count(ChangeLog) == log_rows  # nothing written again
    assert await count(TripStop) == 1


async def test_an_op_id_reused_for_something_else_is_refused(user_client, imported):
    save = op("SAVE_PLACE", placeId="gulbenkian")
    await push(user_client, save)
    different = dict(save, placeId="belem-tower")
    results = await push(user_client, different)
    assert statuses(results) == ["OP_ID_REUSED"]


async def test_op_ids_belong_to_one_traveller(user_client, other_client, imported):
    # Omar's phone happening to use the same UUID is not a replay of Sara's.
    save = op("SAVE_PLACE", placeId="gulbenkian")
    assert statuses(await push(user_client, save)) == ["APPLIED"]
    assert statuses(await push(other_client, save)) == ["APPLIED"]
    assert len((await other_client.get(f"{API}/me/saved-places")).json()) == 1


# ------------------------------------------------------- shape errors (422)


@pytest.mark.parametrize(
    "operations",
    [
        [],
        [{"opId": new_id(), "type": "TELEPORT"}],
        [{"opId": new_id(), "type": "SAVE_PLACE"}],  # placeId missing
        [{"opId": "not-a-uuid", "type": "SAVE_PLACE", "placeId": "belem-tower"}],
        [{"opId": new_id(), "type": "CREATE_TRIP", "tripId": new_id(), "cityId": "lisbon", "title": "   "}],
        [{"opId": new_id(), "type": "MOVE_STOP", "stopId": new_id(), "sortKey": "V0"}],  # trailing 0
        [{"opId": new_id(), "type": "MOVE_STOP", "stopId": new_id(), "sortKey": "a-b"}],
        [{"opId": new_id(), "type": "SAVE_PLACE", "placeId": "x"}] * 101,
    ],
    ids=["empty", "unknown-type", "missing-field", "bad-uuid", "blank-title", "trailing-zero", "bad-key", "too-many"],
)
async def test_malformed_pushes_are_422_and_apply_nothing(user_client, imported, operations):
    response = await user_client.post(f"{API}/me/sync/push", json={"operations": operations})
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert await count(SavedPlace) == 0


async def test_push_needs_a_login(client):
    response = await client.post(f"{API}/me/sync/push", json={"operations": []})
    assert response.status_code == 401


# --------------------------------------------------- the change log (triggers)


async def test_every_change_is_logged_and_no_change_is_not(user_client, imported):
    trip_id = new_id()
    stop_id = new_id()
    await push(user_client, create_trip(trip_id), add_stop(stop_id, trip_id, "belem-tower", "V"))
    assert await count(ChangeLog) == 3  # the trip, its owner's membership (Phase 4), the stop

    # The same values again: no UPDATE row changed, nothing logged.
    await push(
        user_client,
        op("RENAME_TRIP", tripId=trip_id, title="Lisbon weekend"),
        op("SET_STOP_VISITED", stopId=stop_id, visited=False),
    )
    assert await count(ChangeLog) == 3

    await push(user_client, op("SET_STOP_VISITED", stopId=stop_id, visited=True))
    assert await count(ChangeLog) == 4


async def test_the_trigger_logs_writes_that_skip_the_service(user_client, imported):
    # A hand-written UPDATE (an admin fix, a future job) is logged too.
    trip_id = new_id()
    await push(user_client, create_trip(trip_id))
    async with TestSessionLocal() as session:
        await session.execute(text("UPDATE trips SET title = 'Fixed by hand' WHERE id = :id"), {"id": trip_id})
        await session.commit()
        entities = (
            await session.execute(
                text("SELECT entity::text, entity_key FROM change_log WHERE entity = 'TRIP' ORDER BY id")
            )
        ).all()
    assert [tuple(row) for row in entities] == [("TRIP", trip_id), ("TRIP", trip_id)]


async def test_one_push_is_one_transaction_id(user_client, imported):
    trip_id = new_id()
    await push(
        user_client,
        create_trip(trip_id),
        add_stop(new_id(), trip_id, "belem-tower", "V"),
        op("SAVE_PLACE", placeId="gulbenkian"),
    )
    async with TestSessionLocal() as session:
        txids = (await session.scalars(select(ChangeLog.txid))).all()
    assert len(txids) == 4  # trip, owner membership, stop, saved place
    assert len(set(txids)) == 1


# --------------------------------------------------------------- rebalancing


async def test_long_keys_make_the_server_rebalance_the_trip(user_client, imported, monkeypatch):
    monkeypatch.setattr(sync_push, "REBALANCE_LENGTH", 3)
    trip_id = new_id()
    await push(
        user_client,
        create_trip(trip_id),
        add_stop(new_id(), trip_id, "belem-tower", "V"),
        add_stop(new_id(), trip_id, "gulbenkian", "W"),
        add_stop(new_id(), trip_id, "time-out-market", "VVVV"),  # squeezed in: 4 characters
    )
    trip = await get_trip(user_client, trip_id)
    keys = []
    for stop in trip["stops"]:
        keys.append(stop["sortKey"])
    assert stop_place_ids(trip) == ["belem-tower", "time-out-market", "gulbenkian"]  # same order
    assert keys == ["V", "W", "X"]  # fresh, short keys


# --------------------------------------------------------------- concurrency


@pytest.fixture
def slow_add_stop(monkeypatch):
    """
    Hold each ADD_STOP right after it read the place (before it counts the
    stops and inserts) until BOTH pushes got there: an asyncio.Barrier for 2.
    So the two always check at the same moment, the worst case. Without it,
    removing the trip lock failed these tests only 1 run in 4 (the second
    request arrives ~20 ms late, usually after the first committed).

    WITH the trip lock the second push never gets there while the first
    holds the lock, so the first gives up waiting after 0.3 s and goes on:
    that's the lock working.
    """
    barrier = asyncio.Barrier(2)
    original = sync_push.SyncPushService._catalog_place

    async def wait_for_the_other_push(self, place_id):
        found = await original(self, place_id)
        try:
            await asyncio.wait_for(barrier.wait(), timeout=0.3)
        except (TimeoutError, asyncio.BrokenBarrierError):
            pass
        return found

    monkeypatch.setattr(sync_push.SyncPushService, "_catalog_place", wait_for_the_other_push)


async def test_two_phones_adding_the_same_place_at_once(user_client, imported, slow_add_stop):
    trip_id = new_id()
    await push(user_client, create_trip(trip_id))
    await warm_up_pool(4)
    phone_a = push(user_client, add_stop(new_id(), trip_id, "belem-tower", "V"))
    phone_b = push(user_client, add_stop(new_id(), trip_id, "belem-tower", "W"))
    results = await asyncio.gather(phone_a, phone_b)
    outcomes = sorted(statuses(results[0]) + statuses(results[1]))
    assert outcomes == ["APPLIED", "DUPLICATE_PLACE"]
    assert len((await get_trip(user_client, trip_id))["stops"]) == 1


async def test_two_phones_racing_for_the_last_free_stop(user_client, imported, monkeypatch, slow_add_stop):
    # Without the trip lock, both would count 1 stop and both get in.
    monkeypatch.setattr(sync_push, "MAX_STOPS_PER_TRIP", 2)
    trip_id = new_id()
    await push(user_client, create_trip(trip_id), add_stop(new_id(), trip_id, "belem-tower", "V"))
    await warm_up_pool(4)
    phone_a = push(user_client, add_stop(new_id(), trip_id, "gulbenkian", "W"))
    phone_b = push(user_client, add_stop(new_id(), trip_id, "time-out-market", "X"))
    results = await asyncio.gather(phone_a, phone_b)
    outcomes = sorted(statuses(results[0]) + statuses(results[1]))
    assert outcomes == ["APPLIED", "TRIP_FULL"]


async def test_the_same_push_arriving_twice_at_once(user_client, imported):
    # A retry that overtakes the original: the second waits for the first's
    # claim on each opId, then answers from it.
    trip_id = new_id()
    operations = [create_trip(trip_id), add_stop(new_id(), trip_id, "belem-tower", "V")]
    await warm_up_pool(4)
    first, second = await asyncio.gather(push(user_client, *operations), push(user_client, *operations))
    assert first == second
    assert statuses(first) == ["APPLIED", "APPLIED"]
    assert await count(TripStop) == 1
    assert await count(ChangeLog) == 3  # trip, owner membership, stop
