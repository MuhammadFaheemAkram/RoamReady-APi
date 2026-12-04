"""Small helpers for the Phase 4 tests: invite, join, look people up, run the push job."""

from httpx import AsyncClient
from sqlalchemy import select

from app.models import User
from tests.conftest import API, TestSessionLocal
from tests.sync_helpers import create_trip, new_id, push, statuses


async def user_id_of(email: str) -> str:
    async with TestSessionLocal() as session:
        return str(await session.scalar(select(User.id).where(User.email == email)))


async def invite(owner: AsyncClient, trip_id: str, role: str = "EDITOR", max_uses: int = 5, days: int = 7) -> dict:
    response = await owner.post(
        f"{API}/me/trips/{trip_id}/invites", json={"role": role, "maxUses": max_uses, "expiresInDays": days}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def accept(client: AsyncClient, token: str):
    return await client.post(f"{API}/invites/accept", json={"token": token})


async def join(owner: AsyncClient, member: AsyncClient, trip_id: str, role: str = "EDITOR") -> None:
    created = await invite(owner, trip_id, role=role)
    response = await accept(member, created["token"])
    assert response.status_code == 200, response.text


async def shared_trip(owner: AsyncClient, *members: tuple[AsyncClient, str], title: str = "Lisbon weekend") -> str:
    """A Lisbon trip of `owner`, with each (client, role) joined. Returns the trip id."""
    trip_id = new_id()
    assert statuses(await push(owner, create_trip(trip_id, title=title))) == ["APPLIED"]
    for client, role in members:
        await join(owner, client, trip_id, role)
    return trip_id


async def members_of(client: AsyncClient, trip_id: str) -> list[tuple[str, str]]:
    """(name, role) per member, in the API's order."""
    response = await client.get(f"{API}/me/trips/{trip_id}/members")
    assert response.status_code == 200, response.text
    found = []
    for member in response.json():
        found.append((member["name"], member["role"]))
    return found


async def activity_texts(client: AsyncClient, trip_id: str) -> list[str]:
    response = await client.get(f"{API}/me/trips/{trip_id}/activity")
    assert response.status_code == 200, response.text
    texts = []
    for item in response.json()["items"]:
        texts.append(item["text"])
    return texts
