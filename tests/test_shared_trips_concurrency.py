"""
Two people, one trip, both offline, then both push AT THE SAME MOMENT (Phase 4).

The server's promises, tested with real concurrent requests (asyncio.gather
on a warm connection pool, so the two pushes really overlap):
  1. no edit is lost that doesn't conflict: a rename and a visited tick by
     two people BOTH survive (each operation touches one field);
  2. the same field: the push that got the trip lock second wins, and every
     phone ends up with that same value;
  3. the same place added twice: one stop, the other DUPLICATE_PLACE;
  4. delete wins: a stop removed by one is not brought back by the other's tick;
  5. every phone converges: after a pull, each one's copy equals the server's.
Which push goes first is up to the scheduler, so the assertions accept
either order and check that the RESULT matches the order that happened.
"""

import asyncio

import pytest
from sqlalchemy import select

from app.models import TripActivity
from tests.conftest import API, TestSessionLocal, warm_up_pool
from tests.sharing_helpers import shared_trip, user_id_of
from tests.sync_helpers import add_stop, apply_changes, new_id, op, pull_all, push, statuses


async def server_view(client, trip_id: str) -> dict:
    """The trip as GET /me/trips/{id} shows it, in the same shape as a phone's local copy."""
    trip = (await client.get(f"{API}/me/trips/{trip_id}")).json()
    stops = {}
    for stop in trip["stops"]:
        stops[stop["id"]] = (stop["placeId"], stop["sortKey"], stop["visited"])
    return {"title": trip["title"], "stops": stops}


def local_view(local: dict, trip_id: str) -> dict:
    stops = {}
    for (entity, key), record in local.items():
        if entity == "STOP" and record["tripId"] == trip_id:
            stops[key] = (record["placeId"], record["sortKey"], record["visited"])
    return {"title": local[("TRIP", trip_id)]["title"], "stops": stops}


async def activity_order(trip_id: str) -> list[tuple[str, str]]:
    """(kind, actor name or '') oldest first: the order the trip lock let things happen."""
    from app.models import User

    async with TestSessionLocal() as session:
        rows = (
            await session.execute(
                select(TripActivity.kind, User.name)
                .outerjoin(User, User.id == TripActivity.actor_id)
                .where(TripActivity.trip_id == trip_id)
                .order_by(TripActivity.id)
            )
        ).all()
    found = []
    for kind, name in rows:
        found.append((kind.value, name or ""))
    return found


@pytest.mark.parametrize("started_first", ["omar", "ali"])
async def test_two_editors_offline_then_both_push_at_once(
    user_client, other_client, third_client, imported, started_first
):
    await warm_up_pool(8)
    trip_id = await shared_trip(user_client, (other_client, "EDITOR"), (third_client, "EDITOR"))
    belem = new_id()
    gulbenkian = new_id()
    await push(
        user_client,
        add_stop(belem, trip_id, "belem-tower", "V"),
        add_stop(gulbenkian, trip_id, "gulbenkian", "W"),
    )

    # Everyone syncs, then Omar and Ali go offline and edit the same trip.
    phones = {}
    cursors = {}
    for name, client in (("sara", user_client), ("omar", other_client), ("ali", third_client)):
        changes, cursors[name] = await pull_all(client)
        phones[name] = apply_changes({}, changes)

    omar_market = new_id()
    ali_market = new_id()
    omar_ops = [
        op("RENAME_TRIP", tripId=trip_id, title="Omar's Lisbon"),
        add_stop(omar_market, trip_id, "time-out-market", "VV"),  # between the two stops
        op("SET_STOP_VISITED", stopId=belem, visited=True),
        op("MOVE_STOP", stopId=gulbenkian, sortKey="F"),  # to the front
    ]
    ali_ops = [
        op("RENAME_TRIP", tripId=trip_id, title="Ali's Lisbon"),
        add_stop(ali_market, trip_id, "time-out-market", "VV"),  # the same place, the same gap
        op("REMOVE_STOP", stopId=belem),
        op("SET_STOP_VISITED", stopId=gulbenkian, visited=True),
    ]

    # Started in both orders (parametrized): the event loop usually lets the
    # first-started push reach the lock first, so both outcomes get tested.
    if started_first == "omar":
        omar_results, ali_results = await asyncio.gather(push(other_client, *omar_ops), push(third_client, *ali_ops))
    else:
        ali_results, omar_results = await asyncio.gather(push(third_client, *ali_ops), push(other_client, *omar_ops))

    order = await activity_order(trip_id)
    omar_renamed_at = order.index(("TRIP_RENAMED", "Omar Khan"))
    ali_renamed_at = order.index(("TRIP_RENAMED", "Ali Raza"))
    omar_first = omar_renamed_at < ali_renamed_at

    # Whole pushes are serialized by the trip lock: one push's operations all
    # come before the other's (each push is one transaction).
    if omar_first:
        assert statuses(omar_results) == ["APPLIED", "APPLIED", "APPLIED", "APPLIED"]
        assert statuses(ali_results) == ["APPLIED", "DUPLICATE_PLACE", "APPLIED", "APPLIED"]
        winning_title = "Ali's Lisbon"
        market_id = omar_market
    else:
        assert statuses(ali_results) == ["APPLIED", "APPLIED", "APPLIED", "APPLIED"]
        # Belém was removed by Ali first: Omar's tick finds no stop (delete wins).
        assert statuses(omar_results) == ["APPLIED", "DUPLICATE_PLACE", "STOP_NOT_FOUND", "APPLIED"]
        winning_title = "Omar's Lisbon"
        market_id = ali_market

    server = await server_view(user_client, trip_id)
    assert server["title"] == winning_title  # the later rename wins
    assert server["stops"] == {
        gulbenkian: ("gulbenkian", "F", True),  # Omar's move AND Ali's tick: both survive
        market_id: ("time-out-market", "VV", False),  # added once
    }  # Belém: removed, and not brought back by the tick

    # Every phone pulls and ends up with exactly the server's trip.
    for name, client in (("sara", user_client), ("omar", other_client), ("ali", third_client)):
        changes, _ = await pull_all(client, cursors[name])
        apply_changes(phones[name], changes)
        assert local_view(phones[name], trip_id) == server, name


class AccessGate:
    """
    Holds every TripAccess check, right AFTER it read the membership, until
    TWO requests got there (an asyncio.Barrier for 2), once armed. The worst
    case on purpose: both requests have checked "is Omar a member?" before
    either acts on the answer. (Phase 3's slow_add_stop does the same for stops.)

    WITH the trip lock the second request is still waiting for the lock, so
    the first gives up waiting after 0.3 s and goes on: that's the lock
    working. WITHOUT it (sabotage: `if lock:` -> `if False:` in
    app/services/trip_access.py) both pass the check, and Omar's stop lands
    AFTER his removal: this test fails every run, where an unaided race
    caught it 1 run in 3.
    """

    def __init__(self, monkeypatch):
        import app.services.sync_push as sync_push
        import app.services.trip_access as trip_access

        self.barrier: asyncio.Barrier | None = None
        original = trip_access.check_access

        async def held_check(*args, **kwargs):
            access = await original(*args, **kwargs)
            if self.barrier is not None:
                try:
                    await asyncio.wait_for(self.barrier.wait(), timeout=0.3)
                except (TimeoutError, asyncio.BrokenBarrierError):
                    pass
            return access

        monkeypatch.setattr(trip_access, "check_access", held_check)  # require_access (REST) looks it up here
        monkeypatch.setattr(sync_push, "check_access", held_check)

    def arm(self) -> None:
        self.barrier = asyncio.Barrier(2)


@pytest.fixture
def access_gate(monkeypatch) -> AccessGate:
    return AccessGate(monkeypatch)


async def test_removing_an_editor_while_they_push(user_client, other_client, imported, access_gate):
    """
    The owner removes Omar at the moment Omar pushes a stop. Both take the
    trip lock, so exactly one of two stories happened, never a mix:
      - Omar's stop went in first, then he was removed (the stop stays: it's the trip's now);
      - he was removed first, and his push is refused (TRIP_NOT_FOUND).
    """
    await warm_up_pool(6)
    trip_id = await shared_trip(user_client, (other_client, "EDITOR"))
    omar = await user_id_of("omar@example.com")
    stop_id = new_id()
    access_gate.arm()

    removal, omar_results = await asyncio.gather(
        user_client.delete(f"{API}/me/trips/{trip_id}/members/{omar}"),
        push(other_client, add_stop(stop_id, trip_id, "belem-tower", "V")),
    )
    assert removal.status_code == 204
    order = await activity_order(trip_id)
    removed_at = order.index(("MEMBER_REMOVED", "Sara Ahmed"))
    trip = (await user_client.get(f"{API}/me/trips/{trip_id}")).json()

    if statuses(omar_results) == ["APPLIED"]:
        assert order.index(("STOP_ADDED", "Omar Khan")) < removed_at
        assert [stop["id"] for stop in trip["stops"]] == [stop_id]
    else:
        assert statuses(omar_results) == ["TRIP_NOT_FOUND"]
        assert ("STOP_ADDED", "Omar Khan") not in order
        assert trip["stops"] == []

    # Either way, Omar's phone ends up without the trip.
    changes, _ = await pull_all(other_client)
    assert apply_changes({}, changes) == {}


async def test_the_owner_deletes_while_an_editor_edits(user_client, other_client, imported):
    await warm_up_pool(6)
    trip_id = await shared_trip(user_client, (other_client, "EDITOR"))
    sara_results, omar_results = await asyncio.gather(
        push(user_client, op("DELETE_TRIP", tripId=trip_id)),
        push(other_client, add_stop(new_id(), trip_id, "belem-tower", "V")),
    )
    assert statuses(sara_results) == ["APPLIED"]
    assert statuses(omar_results)[0] in ("APPLIED", "TRIP_NOT_FOUND")
    for client in (user_client, other_client):
        changes, _ = await pull_all(client)
        assert apply_changes({}, changes) == {}
