"""Small helpers for the Phase 3 tests: build operations, push them, pull everything."""

import uuid

from httpx import AsyncClient

from tests.conftest import API


def new_id() -> str:
    return str(uuid.uuid4())


def op(type_: str, **fields) -> dict:
    """An operation as the app would send it: camelCase keys, a fresh opId."""
    operation = {"opId": new_id(), "type": type_}
    operation.update(fields)
    return operation


def create_trip(trip_id: str, city_id: str = "lisbon", title: str = "Lisbon weekend") -> dict:
    return op("CREATE_TRIP", tripId=trip_id, cityId=city_id, title=title)


def add_stop(stop_id: str, trip_id: str, place_id: str, sort_key: str) -> dict:
    return op("ADD_STOP", stopId=stop_id, tripId=trip_id, placeId=place_id, sortKey=sort_key)


async def push(client: AsyncClient, *operations: dict) -> list[dict]:
    response = await client.post(f"{API}/me/sync/push", json={"operations": list(operations)})
    assert response.status_code == 200, response.text
    return response.json()["results"]


def statuses(results: list[dict]) -> list[str]:
    found = []
    for result in results:
        if result["status"] == "APPLIED":
            found.append("APPLIED")
        else:
            found.append(result["reason"])
    return found


async def pull(client: AsyncClient, cursor: str | None = None, limit: int = 200) -> dict:
    params = {"limit": limit}
    if cursor is not None:
        params["cursor"] = cursor
    response = await client.get(f"{API}/me/sync/pull", params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def pull_all(client: AsyncClient, cursor: str | None = None, limit: int = 200) -> tuple[list[dict], str]:
    """Pull until hasMore is false, like the app does. Returns every change and the final cursor."""
    changes = []
    while True:
        page = await pull(client, cursor, limit)
        changes.extend(page["changes"])
        cursor = page["cursor"]
        if not page["hasMore"]:
            return changes, cursor


def apply_changes(local: dict, changes: list[dict]) -> dict:
    """
    What the app does with a pull: upsert each record, delete tombstones.
    `local` maps (entity, id) -> record. Returns it, for chaining.

    Phase 4: a deleted TRIP takes its stops and members with it (the app's
    foreign keys with ON DELETE CASCADE do the same): it may be a trip you
    were removed from, whose stops will never get tombstones of their own.
    """
    for change in changes:
        key = (change["entity"], change["id"])
        if change["deleted"]:
            local.pop(key, None)
            if change["entity"] == "TRIP":
                for other_key in list(local):
                    record = local[other_key]
                    if other_key[0] in ("STOP", "MEMBER") and record["tripId"] == change["id"]:
                        local.pop(other_key)
        else:
            local[key] = change["record"]
    return local
