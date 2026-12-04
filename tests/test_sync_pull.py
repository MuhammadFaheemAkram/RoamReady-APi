"""
GET /me/sync/pull: changes since a cursor, each row once, tombstones,
paging, and the cursor rule that makes "nothing is ever skipped" true even
when transactions commit out of order (app/models/sync.py).
"""

import asyncio

import pytest
from sqlalchemy import select, text

from app.models import User
from tests.conftest import API, TestSessionLocal, test_engine, warm_up_pool
from tests.sync_helpers import add_stop, apply_changes, create_trip, new_id, op, pull, pull_all, push


def summary(changes: list[dict]) -> list[tuple]:
    """(entity, id, deleted) per change: what the assertions compare."""
    rows = []
    for change in changes:
        rows.append((change["entity"], change["id"], change["deleted"]))
    return rows


async def sara_id() -> str:
    async with TestSessionLocal() as session:
        return str(await session.scalar(select(User.id).where(User.email == "sara@example.com")))


# --------------------------------------------------------------- basics


async def test_a_new_phone_gets_everything_in_a_usable_order(user_client, imported):
    trip_id = new_id()
    stop_id = new_id()
    await push(
        user_client,
        op("SAVE_PLACE", placeId="belem-tower"),
        create_trip(trip_id),
        add_stop(stop_id, trip_id, "belem-tower", "V"),
    )
    page = await pull(user_client)
    assert page["hasMore"] is False
    owner_id = await sara_id()
    assert summary(page["changes"]) == [
        ("SAVED_PLACE", "belem-tower", False),
        ("TRIP", trip_id, False),  # the trip before its stop
        ("MEMBER", f"{trip_id}:{owner_id}", False),  # Phase 4: Sara, its owner
        ("STOP", stop_id, False),
    ]
    assert page["changes"][1]["record"]["role"] == "OWNER"
    assert page["changes"][2]["record"]["name"] == "Sara Ahmed"
    stop = page["changes"][3]["record"]
    assert stop["tripId"] == trip_id
    assert stop["sortKey"] == "V"
    assert stop["name"] == "Belém Tower"
    assert page["changes"][0]["record"]["cityName"] == "Lisbon"


async def test_then_only_what_changed(user_client, imported):
    trip_id = new_id()
    await push(user_client, create_trip(trip_id), op("SAVE_PLACE", placeId="gulbenkian"))
    _, cursor = await pull_all(user_client)

    nothing = await pull(user_client, cursor)
    assert nothing["changes"] == []
    assert nothing["cursor"] == cursor  # nothing new: the same place

    await push(user_client, op("RENAME_TRIP", tripId=trip_id, title="Renamed"))
    page = await pull(user_client, cursor)
    assert summary(page["changes"]) == [("TRIP", trip_id, False)]
    assert page["changes"][0]["record"]["title"] == "Renamed"


async def test_a_row_changed_many_times_comes_once_as_it_is_now(user_client, imported):
    trip_id = new_id()
    await push(user_client, create_trip(trip_id))
    _, cursor = await pull_all(user_client)
    for title in ("One", "Two", "Three"):
        await push(user_client, op("RENAME_TRIP", tripId=trip_id, title=title))
    page = await pull(user_client, cursor)
    assert len(page["changes"]) == 1
    assert page["changes"][0]["record"]["title"] == "Three"


async def test_tombstones(user_client, imported):
    trip_id = new_id()
    kept = new_id()
    removed = new_id()
    await push(
        user_client,
        op("SAVE_PLACE", placeId="gulbenkian"),
        create_trip(trip_id),
        add_stop(kept, trip_id, "belem-tower", "V"),
        add_stop(removed, trip_id, "time-out-market", "W"),
    )
    _, cursor = await pull_all(user_client)

    await push(user_client, op("REMOVE_STOP", stopId=removed), op("UNSAVE_PLACE", placeId="gulbenkian"))
    page = await pull(user_client, cursor)
    assert summary(page["changes"]) == [("STOP", removed, True), ("SAVED_PLACE", "gulbenkian", True)]
    assert page["changes"][0]["record"] is None
    cursor = page["cursor"]

    # Deleting the trip: the trip AND every stop still in it read as deleted
    # (only the trip row changed, but a phone pulling from the start must
    # not resurrect its stops).
    await push(user_client, op("DELETE_TRIP", tripId=trip_id))
    assert summary((await pull(user_client, cursor))["changes"]) == [("TRIP", trip_id, True)]
    everything, _ = await pull_all(user_client)
    local = apply_changes({}, everything)
    assert local == {}


async def test_you_only_see_your_own_data(user_client, other_client, imported):
    await push(other_client, create_trip(new_id()), op("SAVE_PLACE", placeId="paris-eiffel"))
    assert (await pull(user_client))["changes"] == []


async def test_pull_needs_a_login_and_is_never_cached(client, user_client, imported):
    assert (await client.get(f"{API}/me/sync/pull")).status_code == 401
    response = await user_client.get(f"{API}/me/sync/pull")
    assert response.headers["cache-control"] == "private, no-store"


# --------------------------------------------------------------- paging


async def test_paging_gives_the_same_result_as_one_big_page(user_client, imported):
    trip_id = new_id()
    operations = [create_trip(trip_id)]
    places = ["belem-tower", "gulbenkian", "time-out-market"]
    keys = ["V", "W", "X"]
    for index in range(3):
        operations.append(add_stop(new_id(), trip_id, places[index], keys[index]))
        operations.append(op("SAVE_PLACE", placeId=places[index]))
    await push(user_client, *operations)

    one_page, _ = await pull_all(user_client, limit=200)
    pages = []
    cursor = None
    while True:
        page = await pull(user_client, cursor, limit=2)
        pages.append(page)
        cursor = page["cursor"]
        if not page["hasMore"]:
            break
    assert len(pages) == 4  # 8 changes (7 + the owner's membership), 2 per page
    small_pages = []
    for page in pages:
        small_pages.extend(page["changes"])
    assert small_pages == one_page


async def test_pull_costs_the_same_queries_for_3_or_20_changes(user_client, imported, query_counter):
    async def queries_for_a_full_pull() -> tuple[int, int]:
        query_counter.count = 0
        changes, _ = await pull_all(user_client)
        return query_counter.count, len(changes)

    # One row of each kind...
    trip_id = new_id()
    await push(
        user_client,
        op("SAVE_PLACE", placeId="belem-tower"),
        create_trip(trip_id),
        add_stop(new_id(), trip_id, "belem-tower", "V"),
    )
    few_queries, few_changes = await queries_for_a_full_pull()

    # ...then many more of each kind.
    operations = [add_stop(new_id(), trip_id, "gulbenkian", "W"), add_stop(new_id(), trip_id, "time-out-market", "X")]
    for place_id in ("paris-eiffel", "paris-louvre", "rome-colosseum", "rome-trevi", "tokyo-ueno", "gulbenkian"):
        operations.append(op("SAVE_PLACE", placeId=place_id))
    for _ in range(4):
        other_trip = new_id()
        operations.append(create_trip(other_trip))
        operations.append(add_stop(new_id(), other_trip, "belem-tower", "V"))
    await push(user_client, *operations)
    many_queries, many_changes = await queries_for_a_full_pull()

    assert few_changes == 4  # + the trip's owner membership (Phase 4)
    assert many_changes == 4 + len(operations) + 4  # + the 4 new trips' memberships
    # One query per KIND of row, never one per row (no N+1).
    assert many_queries == few_queries


# --------------------------------------------------------------- cursors


@pytest.mark.parametrize("cursor", ["abc", "1", "1.2.3", "-1.0", "1.x"])
async def test_a_malformed_cursor_is_a_422(user_client, cursor):
    response = await user_client.get(f"{API}/me/sync/pull", params={"cursor": cursor})
    assert response.status_code == 422
    assert response.json()["errors"][0]["field"] == "cursor"


async def test_a_cursor_from_the_future_means_start_again(user_client):
    response = await user_client.get(f"{API}/me/sync/pull", params={"cursor": "9999999999999.1"})
    assert response.status_code == 409
    assert response.json()["code"] == "SYNC_RESET_REQUIRED"


# --------------------------------------------- the commit-order race, made real


async def insert_trip(connection, trip_id: str, owner_id: str, title: str) -> None:
    """A trip and its owner's membership (Phase 4: the pull reads the trips you're a MEMBER of)."""
    await connection.execute(
        text("INSERT INTO trips (id, owner_id, city_id, title) VALUES (:id, :owner, 'lisbon', :title)"),
        {"id": trip_id, "owner": owner_id, "title": title},
    )
    await connection.execute(
        text("INSERT INTO trip_members (trip_id, user_id, role, joined_at) VALUES (:id, :owner, 'OWNER', now())"),
        {"id": trip_id, "owner": owner_id},
    )


def trips_only(changes: list[dict]) -> list[dict]:
    trips = []
    for change in changes:
        if change["entity"] == "TRIP":
            trips.append(change)
    return trips


async def test_a_slow_commit_is_never_skipped(user_client, imported):
    """
    The race from app/models/sync.py, with two real connections:

        A: INSERT (log id 1) .................... COMMIT
        B:     INSERT (log id 2) ... COMMIT
        phone pulls here
    A naive cursor ("the biggest id I've seen" = 2) would skip id 1 forever.
    """
    owner = await sara_id()
    _, cursor = await pull_all(user_client)
    slow_trip = new_id()
    fast_trip = new_id()

    async with test_engine.connect() as slow, test_engine.connect() as fast:
        slow_transaction = await slow.begin()
        await insert_trip(slow, slow_trip, owner, "Slow")

        async with fast.begin():
            await insert_trip(fast, fast_trip, owner, "Fast")

        ids = (await fast.execute(text("SELECT entity_key, id FROM change_log WHERE entity = 'TRIP' ORDER BY id"))).all()
        # Only B's row is visible yet, and its id is BIGGER than A's (A's is
        # still uncommitted, so we see just one row, id >= 2).
        assert [row.entity_key for row in ids] == [fast_trip]

        while_slow_runs = await pull(user_client, cursor)
        await slow_transaction.commit()

    after = await pull(user_client, while_slow_runs["cursor"])
    delivered = summary(trips_only(while_slow_runs["changes"] + after["changes"]))
    # 1. Nothing lost: both trips reached the phone.
    assert delivered == [("TRIP", slow_trip, False), ("TRIP", fast_trip, False)]
    # 2. How: B was held back while A ran (A might still have written rows
    #    that belong BEFORE B), then both came, in order.
    assert while_slow_runs["changes"] == []


async def test_an_older_transaction_writing_last_comes_first(user_client, imported):
    """
    The other shape of the same race: A started FIRST (smaller txid) but
    writes its row LAST (bigger log id). Ordering by txid puts it first.
    """
    owner = await sara_id()
    _, cursor = await pull_all(user_client)
    early_trip = new_id()
    late_trip = new_id()

    async with test_engine.connect() as early, test_engine.connect() as late:
        early_transaction = await early.begin()
        await early.execute(text("SELECT pg_current_xact_id()"))  # takes its txid now

        async with late.begin():
            await insert_trip(late, late_trip, owner, "Late")

        await insert_trip(early, early_trip, owner, "Early")  # a bigger log id
        while_early_runs = await pull(user_client, cursor)
        await early_transaction.commit()

    after = await pull(user_client, while_early_runs["cursor"])
    delivered = summary(trips_only(while_early_runs["changes"] + after["changes"]))
    assert delivered == [("TRIP", early_trip, False), ("TRIP", late_trip, False)]
    assert while_early_runs["changes"] == []


async def test_two_phones_pushing_and_pulling_at_once_converge(user_client, imported):
    """
    Phone A and phone B (the same traveller) push batches while pulling over
    and over, all at the same time. At the end, after a last pull, each
    phone's local copy must equal the server's: nothing lost, nothing extra.
    """
    await warm_up_pool(6)
    trip_ids = [new_id(), new_id(), new_id(), new_id()]

    async def phone(my_trips: list[str], local: dict) -> str:
        cursor = None
        for trip_id in my_trips:
            await push(user_client, create_trip(trip_id, title=f"Trip {trip_id[:4]}"))
            changes, cursor = await pull_all(user_client, cursor, limit=3)
            apply_changes(local, changes)
        await push(user_client, op("RENAME_TRIP", tripId=my_trips[0], title="Renamed"))
        changes, cursor = await pull_all(user_client, cursor, limit=3)
        apply_changes(local, changes)
        return cursor

    phone_a: dict = {}
    phone_b: dict = {}
    cursor_a, cursor_b = await asyncio.gather(phone(trip_ids[:2], phone_a), phone(trip_ids[2:], phone_b))

    # A final pull each (what the app does on its next sync).
    apply_changes(phone_a, (await pull_all(user_client, cursor_a))[0])
    apply_changes(phone_b, (await pull_all(user_client, cursor_b))[0])

    server = (await user_client.get(f"{API}/me/trips")).json()
    server_titles = {}
    for trip in server:
        server_titles[trip["id"]] = trip["title"]
    for local in (phone_a, phone_b):
        local_titles = {}
        for (entity, key), record in local.items():
            assert entity in ("TRIP", "MEMBER")
            if entity == "TRIP":
                local_titles[key] = record["title"]
        assert local_titles == server_titles
    assert len(server_titles) == 4
