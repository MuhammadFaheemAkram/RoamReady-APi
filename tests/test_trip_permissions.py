"""
THE PERMISSION SWEEP (Phase 4): every trip route and every trip operation,
tried as a STRANGER, a VIEWER, an EDITOR and the OWNER, against one table of
expected answers. One check decides them all (app/services/trip_access.py);
this file is what proves no route forgot to ask it.

    stranger  404 / TRIP_NOT_FOUND: they must not even learn the trip exists
    viewer    reads; 403 INSUFFICIENT_ROLE for any change
    editor    reads and edits; 403 for owner-only actions
    owner     everything

A new trip route without a row here is a review question: "who may call it?"
"""

import pytest

from tests.conftest import API, bearer, create_user, login, make_client
from tests.sharing_helpers import invite, join, user_id_of
from tests.sync_helpers import add_stop, create_trip, new_id, op, pull_all, push, statuses

ROLES = ["stranger", "viewer", "editor", "owner"]


@pytest.fixture
async def people(client, user_client, other_client, third_client, imported):
    """Sara owns a Paris trip with 2 stops; Omar views it; Ali edits it; Zoe is a stranger."""
    await create_user("zoe@example.com", name="Zoe Stranger")
    tokens = await login(client, "zoe@example.com")
    async with make_client(bearer(tokens)) as zoe:
        trip_id = new_id()
        stop_ids = [new_id(), new_id()]
        operations = [
            create_trip(trip_id, city_id="paris", title="Paris"),
            add_stop(stop_ids[0], trip_id, "paris-eiffel", "V"),
            add_stop(stop_ids[1], trip_id, "paris-louvre", "W"),
        ]
        assert set(statuses(await push(user_client, *operations))) == {"APPLIED"}
        await join(user_client, other_client, trip_id, "VIEWER")
        await join(user_client, third_client, trip_id, "EDITOR")
        yield {
            "trip_id": trip_id,
            "stop_ids": stop_ids,
            "clients": {"stranger": zoe, "viewer": other_client, "editor": third_client, "owner": user_client},
        }


# (method, path, body, expected status for stranger, viewer, editor, owner)
ROUTES = [
    ("GET", "/me/trips/{trip}", None, [404, 200, 200, 200]),
    ("GET", "/me/trips/{trip}/members", None, [404, 200, 200, 200]),
    ("GET", "/me/trips/{trip}/activity", None, [404, 200, 200, 200]),
    ("POST", "/me/trips/{trip}/invites", {"role": "VIEWER"}, [404, 403, 403, 201]),
    ("GET", "/me/trips/{trip}/invites", None, [404, 403, 403, 200]),
    ("DELETE", "/me/trips/{trip}/invites/{invite}", None, [404, 403, 403, 204]),
    # The viewer's role set to what it already is: a no-op, so the sweep can run it 4 times.
    ("PATCH", "/me/trips/{trip}/members/{viewer}", {"role": "VIEWER"}, [404, 403, 403, 200]),
    # Removing someone who isn't in the trip: only the owner gets far enough to be told so.
    ("DELETE", "/me/trips/{trip}/members/{nobody}", None, [404, 403, 403, 404]),
]


@pytest.mark.parametrize("method,path,body,expected", ROUTES, ids=[f"{r[0]} {r[1]}" for r in ROUTES])
async def test_every_trip_route_for_every_role(people, user_client, method, path, body, expected):
    invite_id = (await invite(user_client, people["trip_id"]))["id"]
    url = API + path.format(
        trip=people["trip_id"],
        invite=invite_id,
        viewer=await user_id_of("omar@example.com"),
        nobody=new_id(),
    )
    answers = []
    for role in ROLES:
        client = people["clients"][role]
        response = await client.request(method, url, json=body)
        answers.append(response.status_code)
        if response.status_code == 403:
            assert response.json()["code"] == "INSUFFICIENT_ROLE"
    assert answers == expected


async def test_leaving(people):
    trip_id = people["trip_id"]
    answers = []
    for role in ROLES:
        response = await people["clients"][role].post(f"{API}/me/trips/{trip_id}/leave")
        answers.append(response.status_code)
    assert answers == [404, 204, 204, 409]


async def test_every_trip_operation_for_every_role(people):
    trip_id = people["trip_id"]
    stops = people["stop_ids"]

    async def results_for(make_operation) -> list[str]:
        found = []
        for index in range(4):
            role = ROLES[index]
            found.extend(statuses(await push(people["clients"][role], make_operation(index))))
        return found

    assert await results_for(lambda i: op("RENAME_TRIP", tripId=trip_id, title=f"Title {i}")) == [
        "TRIP_NOT_FOUND", "INSUFFICIENT_ROLE", "APPLIED", "APPLIED",
    ]
    assert await results_for(lambda i: op("MOVE_STOP", stopId=stops[0], sortKey=f"Z{i + 1}")) == [
        "STOP_NOT_FOUND", "INSUFFICIENT_ROLE", "APPLIED", "APPLIED",
    ]
    assert await results_for(lambda i: op("SET_STOP_VISITED", stopId=stops[1], visited=i % 2 == 0)) == [
        "STOP_NOT_FOUND", "INSUFFICIENT_ROLE", "APPLIED", "APPLIED",
    ]
    new_places = ["paris-lecomptoir", "paris-luxembourg", "paris-lecomptoir", "paris-luxembourg"]
    assert await results_for(lambda i: add_stop(new_id(), trip_id, new_places[i], f"a{i + 1}")) == [
        "TRIP_NOT_FOUND", "INSUFFICIENT_ROLE", "APPLIED", "APPLIED",
    ]
    # The editor removes the first stop, the owner the second.
    assert await results_for(lambda i: op("REMOVE_STOP", stopId=stops[i % 2])) == [
        "STOP_NOT_FOUND", "INSUFFICIENT_ROLE", "APPLIED", "APPLIED",
    ]
    assert await results_for(lambda i: op("DELETE_TRIP", tripId=trip_id)) == [
        "TRIP_NOT_FOUND", "INSUFFICIENT_ROLE", "INSUFFICIENT_ROLE", "APPLIED",
    ]


async def test_a_stranger_pulls_nothing_of_the_trip(people):
    changes, _ = await pull_all(people["clients"]["stranger"])
    assert changes == []
    trips = (await people["clients"]["stranger"].get(f"{API}/me/trips")).json()
    assert trips == []
