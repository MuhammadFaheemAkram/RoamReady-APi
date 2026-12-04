"""The read-only REST views of a traveller's data: /me/saved-places, /me/trips, /me/trips/{id}."""

from tests.conftest import API
from tests.sync_helpers import add_stop, create_trip, new_id, op, push


async def test_saved_places_newest_first(user_client, imported, frozen_clock):
    frozen_clock.set("2026-12-04T10:00:00Z")
    await push(user_client, op("SAVE_PLACE", placeId="belem-tower"))
    frozen_clock.set("2026-12-04T11:00:00Z")
    await push(user_client, op("SAVE_PLACE", placeId="rome-trevi"))

    saved = (await user_client.get(f"{API}/me/saved-places")).json()
    assert [place["placeId"] for place in saved] == ["rome-trevi", "belem-tower"]
    assert saved[0]["savedAt"] == "2026-12-04T11:00:00.000Z"
    assert saved[0]["cityName"] == "Rome"


async def test_trips_list_with_counts(user_client, other_client, imported):
    lisbon = new_id()
    paris = new_id()
    gone = new_id()
    first = new_id()
    await push(
        user_client,
        create_trip(lisbon),
        add_stop(first, lisbon, "belem-tower", "V"),
        add_stop(new_id(), lisbon, "gulbenkian", "W"),
        add_stop(new_id(), lisbon, "time-out-market", "X"),
        op("SET_STOP_VISITED", stopId=first, visited=True),
    )
    await push(user_client, create_trip(paris, city_id="paris", title="Paris"), create_trip(gone, title="Gone"))
    await push(user_client, op("DELETE_TRIP", tripId=gone))
    await push(other_client, create_trip(new_id(), title="Omar's"))

    trips = (await user_client.get(f"{API}/me/trips")).json()
    by_id = {}
    for trip in trips:
        by_id[trip["id"]] = trip
    assert set(by_id) == {lisbon, paris}  # not the deleted one, not Omar's
    assert by_id[lisbon]["stopCount"] == 3
    assert by_id[lisbon]["visitedCount"] == 1
    assert by_id[paris]["stopCount"] == 0
    assert by_id[paris]["visitedCount"] == 0


async def test_stops_come_in_byte_order_of_their_keys(user_client, imported):
    # "B" < "a" in byte order (and in Python); a dictionary collation says
    # the opposite. The phone computed these keys, so the server must agree.
    trip_id = new_id()
    await push(
        user_client,
        create_trip(trip_id),
        add_stop(new_id(), trip_id, "belem-tower", "a"),
        add_stop(new_id(), trip_id, "gulbenkian", "B"),
        add_stop(new_id(), trip_id, "time-out-market", "Z"),
    )
    trip = (await user_client.get(f"{API}/me/trips/{trip_id}")).json()
    assert [stop["placeId"] for stop in trip["stops"]] == ["gulbenkian", "time-out-market", "belem-tower"]
    assert [stop["sortKey"] for stop in trip["stops"]] == ["B", "Z", "a"]


async def test_a_trip_you_cant_see_is_a_404(user_client, other_client, imported):
    mine = new_id()
    deleted = new_id()
    await push(user_client, create_trip(mine), create_trip(deleted))
    await push(user_client, op("DELETE_TRIP", tripId=deleted))

    assert (await other_client.get(f"{API}/me/trips/{mine}")).status_code == 404
    assert (await user_client.get(f"{API}/me/trips/{deleted}")).status_code == 404
    assert (await user_client.get(f"{API}/me/trips/{new_id()}")).status_code == 404
    assert (await user_client.get(f"{API}/me/trips/not-a-uuid")).status_code == 422


async def test_my_data_needs_a_login_and_is_never_cached(client, user_client, imported):
    for path in ("/me/trips", "/me/saved-places"):
        assert (await client.get(f"{API}{path}")).status_code == 401
        response = await user_client.get(f"{API}{path}")
        assert response.headers["cache-control"] == "private, no-store"
