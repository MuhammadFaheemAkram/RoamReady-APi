"""
/route, /optimize and /split-days (Phase 5), end to end: the proposal's
operations are PUSHED like the app would, and the result is checked.

The Paris trip is planned badly on purpose: Eiffel Tower (west), then
Luxembourg (south), Louvre (north), Le Comptoir (middle). The good walk
from the Eiffel Tower sweeps north to south: Louvre, Le Comptoir, Luxembourg.
"""

from tests.conftest import API
from tests.sharing_helpers import join
from tests.sync_helpers import add_stop, create_trip, new_id, op, push, statuses

BAD_ORDER = ["paris-eiffel", "paris-luxembourg", "paris-louvre", "paris-lecomptoir"]
GOOD_ORDER = ["paris-eiffel", "paris-louvre", "paris-lecomptoir", "paris-luxembourg"]


async def paris_trip(client, places=BAD_ORDER) -> tuple[str, dict[str, str]]:
    """A Paris trip with `places` in that order. Returns the trip id and {place id: stop id}."""
    trip_id = new_id()
    keys = ["F", "V", "k", "t", "w", "y"]
    operations = [create_trip(trip_id, city_id="paris", title="Paris")]
    stop_ids = {}
    for index in range(len(places)):
        stop_ids[places[index]] = new_id()
        operations.append(add_stop(stop_ids[places[index]], trip_id, places[index], keys[index]))
    assert statuses(await push(client, *operations)) == ["APPLIED"] * len(operations)
    return trip_id, stop_ids


async def place_order(client, trip_id: str) -> list[str]:
    response = await client.get(f"{API}/me/trips/{trip_id}")
    return [stop["placeId"] for stop in response.json()["stops"]]


async def apply_proposal(client, proposal: dict) -> None:
    """What the app does on "Apply": an opId for each proposed operation, then one push."""
    operations = []
    for proposed in proposal["operations"]:
        operations.append({"opId": new_id(), **proposed})
    if operations:
        assert statuses(await push(client, *operations)) == ["APPLIED"] * len(operations)


# ------------------------------------------------------------------ route


async def test_route_legs_and_totals(user_client, imported):
    trip_id, stop_ids = await paris_trip(user_client)
    response = await user_client.get(f"{API}/me/trips/{trip_id}/route")
    assert response.status_code == 200
    route = response.json()
    assert [stop["stopId"] for stop in route["stops"]] == [stop_ids[place] for place in BAD_ORDER]
    assert len(route["legs"]) == 3
    assert route["legs"][0]["fromStopId"] == stop_ids["paris-eiffel"]
    assert route["legs"][0]["toStopId"] == stop_ids["paris-luxembourg"]

    leg_total = sum(leg["distanceM"] for leg in route["legs"])
    assert abs(route["totals"]["distanceM"] - leg_total) <= 2  # rounding, one metre per leg at most
    # Eiffel -> Luxembourg is about 3.4 km in a straight line.
    assert 3300 < route["legs"][0]["distanceM"] < 3500
    assert route["totals"]["walkingM"] > route["totals"]["distanceM"]
    assert route["totals"]["walkingMinutes"] > 0


async def test_route_of_one_day(user_client, imported):
    trip_id, stop_ids = await paris_trip(user_client)
    response = await user_client.get(f"{API}/me/trips/{trip_id}/route", params={"day": 1})
    assert response.status_code == 409
    assert response.json()["code"] == "TRIP_HAS_NO_DATES"

    await push(
        user_client,
        op("SET_TRIP_DATES", tripId=trip_id, startDate="2027-05-12", endDate="2027-05-13"),
        op("SET_STOP_DAY", stopId=stop_ids["paris-louvre"], dayIndex=2),
        op("SET_STOP_DAY", stopId=stop_ids["paris-lecomptoir"], dayIndex=2),
    )
    route = (await user_client.get(f"{API}/me/trips/{trip_id}/route", params={"day": 2})).json()
    assert [stop["stopId"] for stop in route["stops"]] == [stop_ids["paris-louvre"], stop_ids["paris-lecomptoir"]]
    assert len(route["legs"]) == 1

    response = await user_client.get(f"{API}/me/trips/{trip_id}/route", params={"day": 3})
    assert response.status_code == 422
    assert response.json()["code"] == "DAY_OUT_OF_RANGE"


async def test_route_access(user_client, other_client, third_client, imported):
    trip_id, _ = await paris_trip(user_client)
    await join(user_client, other_client, trip_id, "VIEWER")
    assert (await other_client.get(f"{API}/me/trips/{trip_id}/route")).status_code == 200  # any member
    assert (await third_client.get(f"{API}/me/trips/{trip_id}/route")).status_code == 404  # a stranger
    assert (await other_client.post(f"{API}/me/trips/{trip_id}/optimize")).status_code == 403
    assert (await other_client.post(f"{API}/me/trips/{trip_id}/split-days")).status_code == 403
    assert (await third_client.post(f"{API}/me/trips/{trip_id}/optimize")).status_code == 404


# ------------------------------------------------------------------ optimize


async def test_optimize_proposes_and_the_app_applies(user_client, imported):
    trip_id, stop_ids = await paris_trip(user_client)
    response = await user_client.post(f"{API}/me/trips/{trip_id}/optimize")
    assert response.status_code == 200
    proposal = response.json()

    assert proposal["order"] == [stop_ids[place] for place in GOOD_ORDER]
    assert proposal["after"]["walkingM"] < proposal["before"]["walkingM"]
    assert proposal["savedM"] == proposal["before"]["walkingM"] - proposal["after"]["walkingM"]
    # The fewest moves: Luxembourg goes to the end; the other three keep their keys.
    assert len(proposal["operations"]) == 1
    assert proposal["operations"][0]["type"] == "MOVE_STOP"
    assert proposal["operations"][0]["stopId"] == stop_ids["paris-luxembourg"]

    # Nothing changed yet: it was only a proposal.
    assert await place_order(user_client, trip_id) == BAD_ORDER

    await apply_proposal(user_client, proposal)
    assert await place_order(user_client, trip_id) == GOOD_ORDER
    route = (await user_client.get(f"{API}/me/trips/{trip_id}/route")).json()
    assert route["totals"] == proposal["after"]  # one formula for both

    # Optimizing an optimized trip proposes nothing.
    again = (await user_client.post(f"{API}/me/trips/{trip_id}/optimize")).json()
    assert again["operations"] == []
    assert again["savedM"] == 0


async def test_optimize_from_another_start(user_client, imported):
    trip_id, stop_ids = await paris_trip(user_client, GOOD_ORDER)
    body = {"startStopId": stop_ids["paris-luxembourg"]}
    proposal = (await user_client.post(f"{API}/me/trips/{trip_id}/optimize", json=body)).json()
    # From the south end, the walk goes north and finishes at the Eiffel Tower.
    expected = ["paris-luxembourg", "paris-lecomptoir", "paris-louvre", "paris-eiffel"]
    assert proposal["order"] == [stop_ids[place] for place in expected]
    await apply_proposal(user_client, proposal)
    assert await place_order(user_client, trip_id) == expected

    response = await user_client.post(f"{API}/me/trips/{trip_id}/optimize", json={"startStopId": new_id()})
    assert response.status_code == 422
    assert response.json()["code"] == "START_STOP_NOT_FOUND"


async def test_optimize_one_day_leaves_the_others_alone(user_client, imported):
    trip_id, stop_ids = await paris_trip(user_client)
    await push(
        user_client,
        op("SET_TRIP_DATES", tripId=trip_id, startDate="2027-05-12", endDate="2027-05-13"),
        op("SET_STOP_DAY", stopId=stop_ids["paris-eiffel"], dayIndex=1),
        op("SET_STOP_DAY", stopId=stop_ids["paris-luxembourg"], dayIndex=1),
        op("SET_STOP_DAY", stopId=stop_ids["paris-louvre"], dayIndex=1),
    )
    proposal = (await user_client.post(f"{API}/me/trips/{trip_id}/optimize", json={"dayIndex": 1})).json()
    assert proposal["dayIndex"] == 1
    assert stop_ids["paris-lecomptoir"] not in proposal["order"]
    moved = {operation["stopId"] for operation in proposal["operations"]}
    assert stop_ids["paris-lecomptoir"] not in moved


async def test_optimize_rejects_unknown_fields(user_client, imported):
    trip_id, _ = await paris_trip(user_client)
    response = await user_client.post(f"{API}/me/trips/{trip_id}/optimize", json={"dayIndx": 1})
    assert response.status_code == 422


# ------------------------------------------------------------------ split into days


async def test_split_days_needs_dates(user_client, imported):
    trip_id, _ = await paris_trip(user_client)
    response = await user_client.post(f"{API}/me/trips/{trip_id}/split-days")
    assert response.status_code == 409
    assert response.json()["code"] == "TRIP_HAS_NO_DATES"


async def test_split_days_proposes_and_the_app_applies(user_client, imported):
    trip_id, stop_ids = await paris_trip(user_client)
    await push(user_client, op("SET_TRIP_DATES", tripId=trip_id, startDate="2027-05-12", endDate="2027-05-13"))

    proposal = (await user_client.post(f"{API}/me/trips/{trip_id}/split-days")).json()
    assert proposal["dayCount"] == 2
    day_one = [stop_ids[place] for place in ["paris-eiffel", "paris-louvre"]]
    day_two = [stop_ids[place] for place in ["paris-lecomptoir", "paris-luxembourg"]]
    assert [day["stopIds"] for day in proposal["days"]] == [day_one, day_two]
    types = [operation["type"] for operation in proposal["operations"]]
    assert types.count("SET_STOP_DAY") == 4  # every stop gets a day
    assert types[:4] == ["SET_STOP_DAY"] * 4  # days first, then the moves

    await apply_proposal(user_client, proposal)
    trip = (await user_client.get(f"{API}/me/trips/{trip_id}")).json()
    days = [(stop["placeId"], stop["dayIndex"]) for stop in trip["stops"]]
    assert days == [("paris-eiffel", 1), ("paris-louvre", 1), ("paris-lecomptoir", 2), ("paris-luxembourg", 2)]

    # A FIXED POINT: splitting a trip that is already split proposes nothing.
    again = (await user_client.post(f"{API}/me/trips/{trip_id}/split-days")).json()
    assert again["operations"] == []


async def test_more_days_than_stops(user_client, imported):
    trip_id, _ = await paris_trip(user_client, ["paris-eiffel", "paris-louvre"])
    await push(user_client, op("SET_TRIP_DATES", tripId=trip_id, startDate="2027-05-12", endDate="2027-05-15"))
    proposal = (await user_client.post(f"{API}/me/trips/{trip_id}/split-days")).json()
    assert [len(day["stopIds"]) for day in proposal["days"]] == [1, 1, 0, 0]
    assert proposal["days"][2]["totals"] == {"distanceM": 0, "walkingM": 0, "walkingMinutes": 0}
