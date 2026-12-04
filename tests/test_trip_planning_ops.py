"""
Phase 5's push operations: SET_TRIP_DATES, SET_STOP_DAY, SET_STOP_NOTE,
and SET_STOP_VISITED's optional visitedAt. Plus what they put in the pull,
in the trip reads (status / currentDay in the CITY's clock) and in the
trip's history.
"""

from app.schemas.sync import SetStopVisitedOp
from app.services.sync_push import payload_hash
from tests.conftest import API
from tests.sharing_helpers import activity_texts, shared_trip
from tests.sync_helpers import add_stop, apply_changes, create_trip, new_id, op, pull_all, push, statuses


def set_dates(trip_id: str, start: str | None, end: str | None) -> dict:
    return op("SET_TRIP_DATES", tripId=trip_id, startDate=start, endDate=end)


def set_day(stop_id: str, day: int | None) -> dict:
    return op("SET_STOP_DAY", stopId=stop_id, dayIndex=day)


async def lisbon_trip_with_stops(client) -> tuple[str, list[str]]:
    trip_id = new_id()
    stops = [new_id(), new_id(), new_id()]
    results = await push(
        client,
        create_trip(trip_id),
        add_stop(stops[0], trip_id, "belem-tower", "F"),
        add_stop(stops[1], trip_id, "gulbenkian", "V"),
        add_stop(stops[2], trip_id, "time-out-market", "k"),
    )
    assert statuses(results) == ["APPLIED"] * 4
    return trip_id, stops


async def read_trip(client, trip_id: str) -> dict:
    response = await client.get(f"{API}/me/trips/{trip_id}")
    assert response.status_code == 200, response.text
    return response.json()


async def stop_days(client, trip_id: str) -> list:
    return [stop["dayIndex"] for stop in (await read_trip(client, trip_id))["stops"]]


# ------------------------------------------------------------------ trip dates


async def test_set_dates_and_read_them_back(user_client, imported):
    trip_id, _ = await lisbon_trip_with_stops(user_client)
    assert statuses(await push(user_client, set_dates(trip_id, "2027-05-12", "2027-05-14"))) == ["APPLIED"]

    trip = await read_trip(user_client, trip_id)
    assert (trip["startDate"], trip["endDate"]) == ("2027-05-12", "2027-05-14")
    assert (trip["status"], trip["dayCount"], trip["currentDay"]) == ("UPCOMING", 3, None)

    changes, _ = await pull_all(user_client)
    local = apply_changes({}, changes)
    assert local[("TRIP", trip_id)]["startDate"] == "2027-05-12"
    assert "Sara Ahmed set the dates to 12–14 May" in await activity_texts(user_client, trip_id)


async def test_same_dates_again_change_nothing(user_client, imported):
    trip_id, _ = await lisbon_trip_with_stops(user_client)
    await push(user_client, set_dates(trip_id, "2027-05-12", "2027-05-14"))
    _, cursor = await pull_all(user_client)
    assert statuses(await push(user_client, set_dates(trip_id, "2027-05-12", "2027-05-14"))) == ["APPLIED"]
    changes, _ = await pull_all(user_client, cursor)
    assert changes == []  # no UPDATE, so no change_log row


async def test_date_shapes_are_checked(user_client, imported):
    trip_id = new_id()
    await push(user_client, create_trip(trip_id))
    for bad in [
        set_dates(trip_id, "2027-05-12", None),  # one without the other
        set_dates(trip_id, "2027-05-14", "2027-05-12"),  # ends before it starts
        set_dates(trip_id, "1999-05-12", "1999-05-14"),  # outside the sane range
    ]:
        response = await user_client.post(f"{API}/me/sync/push", json={"operations": [bad]})
        assert response.status_code == 422, bad


async def test_a_trip_is_at_most_30_days(user_client, imported):
    trip_id = new_id()
    await push(user_client, create_trip(trip_id))
    assert statuses(await push(user_client, set_dates(trip_id, "2027-05-01", "2027-05-30"))) == ["APPLIED"]
    assert statuses(await push(user_client, set_dates(trip_id, "2027-05-01", "2027-05-31"))) == ["TRIP_TOO_LONG"]


async def test_shortening_the_trip_unschedules_the_stops_past_its_end(user_client, imported):
    trip_id, stops = await lisbon_trip_with_stops(user_client)
    await push(user_client, set_dates(trip_id, "2027-05-12", "2027-05-14"))
    await push(user_client, set_day(stops[0], 1), set_day(stops[1], 2), set_day(stops[2], 3))
    _, cursor = await pull_all(user_client)

    assert statuses(await push(user_client, set_dates(trip_id, "2027-05-12", "2027-05-13"))) == ["APPLIED"]
    assert await stop_days(user_client, trip_id) == [1, 2, None]
    # The server's own change to the third stop syncs like any edit.
    changes, _ = await pull_all(user_client, cursor)
    changed = {(change["entity"], change["id"]) for change in changes}
    assert changed == {("TRIP", trip_id), ("STOP", stops[2])}


async def test_moving_the_trip_keeps_every_stops_day(user_client, imported):
    trip_id, stops = await lisbon_trip_with_stops(user_client)
    await push(user_client, set_dates(trip_id, "2027-05-12", "2027-05-14"))
    await push(user_client, set_day(stops[0], 1), set_day(stops[2], 3))
    await push(user_client, set_dates(trip_id, "2027-06-02", "2027-06-04"))
    assert await stop_days(user_client, trip_id) == [1, None, 3]


async def test_removing_the_dates_unschedules_every_stop(user_client, imported):
    trip_id, stops = await lisbon_trip_with_stops(user_client)
    await push(user_client, set_dates(trip_id, "2027-05-12", "2027-05-14"))
    await push(user_client, set_day(stops[0], 1), set_day(stops[1], 2))
    assert statuses(await push(user_client, set_dates(trip_id, None, None))) == ["APPLIED"]
    trip = await read_trip(user_client, trip_id)
    assert (trip["startDate"], trip["status"], trip["dayCount"]) == (None, "NO_DATES", None)
    assert await stop_days(user_client, trip_id) == [None, None, None]
    assert (await activity_texts(user_client, trip_id))[0] == "Sara Ahmed removed the trip's dates"


async def test_current_day_is_the_citys_day(user_client, imported, frozen_clock):
    """
    A Tokyo trip on 12-14 May. At 16:00 UTC on 12 May it's already 01:00 on
    13 May in Tokyo: day 2, even though UTC (and the traveller in Lisbon)
    still says the 12th.
    """
    trip_id = new_id()
    await push(user_client, create_trip(trip_id, city_id="tokyo", title="Tokyo"))
    await push(user_client, set_dates(trip_id, "2027-05-12", "2027-05-14"))

    frozen_clock.set("2027-05-12T14:00:00Z")  # 23:00 in Tokyo
    trip = await read_trip(user_client, trip_id)
    assert (trip["status"], trip["currentDay"]) == ("ONGOING", 1)

    frozen_clock.set("2027-05-12T16:00:00Z")  # 01:00 on the 13th in Tokyo
    assert (await read_trip(user_client, trip_id))["currentDay"] == 2

    frozen_clock.set("2027-05-14T15:00:00Z")  # 00:00 on the 15th in Tokyo
    listed = (await user_client.get(f"{API}/me/trips")).json()
    assert (listed[0]["status"], listed[0]["currentDay"], listed[0]["dayCount"]) == ("FINISHED", None, 3)


# ------------------------------------------------------------------ stop days


async def test_stop_days_need_dates_and_a_day_inside_the_trip(user_client, imported):
    trip_id, stops = await lisbon_trip_with_stops(user_client)
    assert statuses(await push(user_client, set_day(stops[0], 1))) == ["TRIP_HAS_NO_DATES"]
    await push(user_client, set_dates(trip_id, "2027-05-12", "2027-05-13"))
    assert statuses(await push(user_client, set_day(stops[0], 3))) == ["DAY_OUT_OF_RANGE"]
    assert statuses(await push(user_client, set_day(stops[0], 2), set_day(stops[1], 1))) == ["APPLIED", "APPLIED"]
    assert await stop_days(user_client, trip_id) == [2, 1, None]
    # Back to "not scheduled" is always fine.
    assert statuses(await push(user_client, set_day(stops[0], None))) == ["APPLIED"]
    assert await stop_days(user_client, trip_id) == [None, 1, None]

    texts = await activity_texts(user_client, trip_id)
    assert texts[0] == "Sara Ahmed unscheduled Belém Tower"
    assert "Sara Ahmed moved Gulbenkian Museum to day 1" in texts


async def test_day_index_shape(user_client, imported):
    stop_id = new_id()
    for bad_day in [0, 31, "two"]:
        response = await user_client.post(f"{API}/me/sync/push", json={"operations": [set_day(stop_id, bad_day)]})
        assert response.status_code == 422


async def test_a_viewer_cannot_plan_days(user_client, other_client, imported):
    trip_id = await shared_trip(user_client, (other_client, "VIEWER"))
    stop_id = new_id()
    await push(user_client, add_stop(stop_id, trip_id, "belem-tower", "V"), set_dates(trip_id, "2027-05-12", "2027-05-13"))
    results = await push(
        other_client,
        set_day(stop_id, 1),
        set_dates(trip_id, "2027-06-01", "2027-06-02"),
        op("SET_STOP_NOTE", stopId=stop_id, note="Hi"),
    )
    assert statuses(results) == ["INSUFFICIENT_ROLE"] * 3


# ------------------------------------------------------------------ notes


async def test_notes_are_trimmed_and_empty_removes_them(user_client, imported):
    trip_id, stops = await lisbon_trip_with_stops(user_client)
    await push(user_client, op("SET_STOP_NOTE", stopId=stops[0], note="  Book tickets online  "))
    assert (await read_trip(user_client, trip_id))["stops"][0]["note"] == "Book tickets online"
    await push(user_client, op("SET_STOP_NOTE", stopId=stops[0], note="   "))
    assert (await read_trip(user_client, trip_id))["stops"][0]["note"] is None
    texts = await activity_texts(user_client, trip_id)
    assert texts[:2] == ["Sara Ahmed removed the note on Belém Tower", "Sara Ahmed edited the note on Belém Tower"]

    too_long = op("SET_STOP_NOTE", stopId=stops[0], note="x" * 501)
    response = await user_client.post(f"{API}/me/sync/push", json={"operations": [too_long]})
    assert response.status_code == 422


# ------------------------------------------------------------------ visited at


async def test_visited_at_is_the_phones_time_but_never_the_future(user_client, imported, frozen_clock):
    trip_id, stops = await lisbon_trip_with_stops(user_client)
    frozen_clock.set("2027-05-12T20:00:00Z")
    results = await push(
        user_client,
        # Ticked offline at 10:15, pushed at 20:00.
        op("SET_STOP_VISITED", stopId=stops[0], visited=True, visitedAt="2027-05-12T11:15:00+01:00"),
        # A phone whose clock is a day ahead.
        op("SET_STOP_VISITED", stopId=stops[1], visited=True, visitedAt="2027-05-13T20:00:00Z"),
        # No time sent: the push's.
        op("SET_STOP_VISITED", stopId=stops[2], visited=True),
    )
    assert statuses(results) == ["APPLIED"] * 3
    visited = [stop["visitedAt"] for stop in (await read_trip(user_client, trip_id))["stops"]]
    assert visited == ["2027-05-12T10:15:00.000Z", "2027-05-12T20:00:00.000Z", "2027-05-12T20:00:00.000Z"]

    await push(user_client, op("SET_STOP_VISITED", stopId=stops[0], visited=False))
    assert (await read_trip(user_client, trip_id))["stops"][0]["visitedAt"] is None


async def test_visited_at_needs_an_offset(user_client, imported):
    operation = op("SET_STOP_VISITED", stopId=new_id(), visited=True, visitedAt="2027-05-12T10:15:00")
    response = await user_client.post(f"{API}/me/sync/push", json={"operations": [operation]})
    assert response.status_code == 422


def test_old_operations_hash_as_before():
    """
    A SET_STOP_VISITED stored before Phase 5 was hashed WITHOUT visitedAt.
    Its retry after the upgrade must hash the same, or it would be refused
    as OP_ID_REUSED (payload_hash leaves nulls out).
    """
    import hashlib
    import json

    fields = {"opId": "6f1c0000-0000-4000-8000-000000000001", "type": "SET_STOP_VISITED",
              "stopId": "c41a0000-0000-4000-8000-000000000002", "visited": True}
    phase_3_hash = hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert payload_hash(SetStopVisitedOp.model_validate(fields)) == phase_3_hash
