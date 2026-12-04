"""
The admin catalog (Phase 6): roles, If-Match, the content rules, versions,
the audit log, pack rebuilds, and the file import respecting an editor's work.
"""

import asyncio

from sqlalchemy import select

from app.domain.content import Content
from app.jobs.pack_jobs import build_pack, refresh_packs
from app.models import City
from tests.conftest import API, TestSessionLocal, import_catalog, real_content

BELEM = "belem-tower"


async def city_with_etag(client, city_id: str = "lisbon") -> tuple[dict, str]:
    response = await client.get(f"{API}/admin/cities/{city_id}")
    assert response.status_code == 200, response.text
    return response.json(), response.headers["etag"]


async def place_with_etag(client, place_id: str = BELEM) -> tuple[dict, str]:
    response = await client.get(f"{API}/admin/places/{place_id}")
    assert response.status_code == 200, response.text
    return response.json(), response.headers["etag"]


async def patch_city(client, body: dict, etag: str | None, city_id: str = "lisbon"):
    headers = {} if etag is None else {"If-Match": etag}
    return await client.patch(f"{API}/admin/cities/{city_id}", json=body, headers=headers)


async def patch_place(client, body: dict, etag: str | None, place_id: str = BELEM):
    headers = {} if etag is None else {"If-Match": etag}
    return await client.patch(f"{API}/admin/places/{place_id}", json=body, headers=headers)


NEW_PLACE = {
    "id": "lx-factory",
    "name": "LX Factory",
    "description": "A former industrial complex full of shops, cafés and street art.",
    "category": "CULTURE",
    "imageUrl": "https://images.example.com/lx-factory.jpg",
    "rating": 4.5,
    "latitude": 38.7036,
    "longitude": -9.1785,
}


# ------------------------------------------------------------------ who may


async def test_only_editors(client, user_client, editor_client, imported):
    assert (await client.get(f"{API}/admin/cities")).status_code == 401
    assert (await user_client.get(f"{API}/admin/cities")).status_code == 403
    response = await editor_client.get(f"{API}/admin/cities")
    assert response.status_code == 200
    assert len(response.json()) == 8
    assert response.headers["cache-control"] == "private, no-store"


# ------------------------------------------------------------------ If-Match


async def test_editing_a_city_needs_the_current_etag(editor_client, imported, recorded_jobs):
    city, etag = await city_with_etag(editor_client)
    body = {"description": "Seven hills, yellow trams and the best custard tarts in the world."}

    response = await patch_city(editor_client, body, None)
    assert response.status_code == 428
    response = await patch_city(editor_client, body, '"a-0000000000000000"')
    assert response.status_code == 412

    response = await patch_city(editor_client, body, etag)
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["description"] == body["description"]
    assert updated["version"] == city["version"] + 1
    assert updated["editedAt"] is not None
    assert response.headers["etag"] != etag
    assert recorded_jobs.job_ids() == [f"pack:lisbon:v{updated['version']}"]

    # The old ETag is now stale; W/ and lists are understood.
    assert (await patch_city(editor_client, {"name": "Lisboa"}, etag)).status_code == 412
    weak_list = f'"a-stale", W/{response.headers["etag"]}'
    assert (await patch_city(editor_client, {"name": "Lisboa"}, weak_list)).status_code == 200


async def test_two_editors_one_wins_the_other_reloads(editor_client, imported):
    _, etag = await city_with_etag(editor_client)
    results = await asyncio.gather(
        patch_city(editor_client, {"country": "Portugal (PT)"}, etag),
        patch_city(editor_client, {"name": "Lisboa"}, etag),
    )
    assert sorted(response.status_code for response in results) == [200, 412]


async def test_a_place_edit_does_not_block_the_city(editor_client, imported):
    _, city_tag = await city_with_etag(editor_client)
    _, place_tag = await place_with_etag(editor_client)
    assert (await patch_place(editor_client, {"rating": 4.9}, place_tag)).status_code == 200
    # Different rows, different ETags: the city's is still current.
    assert (await patch_city(editor_client, {"name": "Lisboa"}, city_tag)).status_code == 200


async def test_sending_the_same_values_changes_nothing(editor_client, imported, recorded_jobs):
    city, etag = await city_with_etag(editor_client)
    response = await patch_city(editor_client, {"name": city["name"]}, etag)
    assert response.status_code == 200
    assert response.json()["version"] == city["version"]
    assert response.json()["editedAt"] is None
    assert recorded_jobs.jobs == []
    assert (await editor_client.get(f"{API}/admin/audit")).json()["items"] == []


async def test_null_and_unknown_fields_are_refused(editor_client, imported):
    _, etag = await city_with_etag(editor_client)
    assert (await patch_city(editor_client, {"name": None}, etag)).status_code == 422
    assert (await patch_city(editor_client, {"nmae": "Lisboa"}, etag)).status_code == 422


# ------------------------------------------------------------------ the content rules


async def test_the_content_files_rules_apply(editor_client, imported):
    _, etag = await city_with_etag(editor_client)
    # Bounds that leave Belém Tower outside.
    response = await patch_city(
        editor_client, {"bounds": {"south": 38.70, "west": -9.20, "north": 38.80, "east": -9.08}}, etag
    )
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "CONTENT_RULES"
    assert any("'belem-tower' is outside Lisbon's bounds" in error["message"] for error in body["errors"])

    assert (await patch_city(editor_client, {"timeZone": "Europe/Lisbonn"}, etag)).status_code == 422

    # A place moved 400 km: "latitude and longitude swapped? a lost minus sign?"
    _, place_tag = await place_with_etag(editor_client)
    response = await patch_place(editor_client, {"longitude": -4.216}, place_tag)
    assert response.status_code == 422
    assert "km from Lisbon's centre" in response.json()["errors"][0]["message"]
    # Nothing was saved.
    assert (await place_with_etag(editor_client))[0]["longitude"] == -9.216


async def test_create_a_place(client, editor_client, imported, recorded_jobs):
    response = await editor_client.post(f"{API}/admin/cities/lisbon/places", json=NEW_PLACE)
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "ACTIVE"
    assert "etag" in response.headers
    public = [place["id"] for place in (await client.get(f"{API}/cities/lisbon/places")).json()]
    assert "lx-factory" in public
    assert (await client.get(f"{API}/cities/lisbon")).json()["placeCount"] == 4

    again = await editor_client.post(f"{API}/admin/cities/lisbon/places", json=NEW_PLACE)
    assert again.status_code == 409
    assert again.json()["code"] == "PLACE_ID_TAKEN"

    reserved = await editor_client.post(f"{API}/admin/cities/lisbon/places", json={**NEW_PLACE, "id": "nearby"})
    assert reserved.status_code == 422
    elsewhere = {**NEW_PLACE, "id": "eiffel-copy", "latitude": 48.8584, "longitude": 2.2945}
    assert (await editor_client.post(f"{API}/admin/cities/lisbon/places", json=elsewhere)).status_code == 422
    same_spot = {**NEW_PLACE, "id": "belem-copy", "latitude": 38.6916, "longitude": -9.216}
    assert (await editor_client.post(f"{API}/admin/cities/lisbon/places", json=same_spot)).status_code == 422


async def test_retire_and_restore_a_place(client, editor_client, imported):
    _, tag = await place_with_etag(editor_client)
    response = await patch_place(editor_client, {"status": "RETIRED"}, tag)
    assert response.status_code == 200
    public = [place["id"] for place in (await client.get(f"{API}/cities/lisbon/places")).json()]
    assert BELEM not in public
    assert (await client.get(f"{API}/places/{BELEM}")).status_code == 404
    # The admin list still shows it.
    admin_list = (await editor_client.get(f"{API}/admin/cities/lisbon/places")).json()
    assert {place["id"]: place["status"] for place in admin_list}[BELEM] == "RETIRED"

    response = await patch_place(editor_client, {"status": "ACTIVE"}, response.headers["etag"])
    assert response.status_code == 200
    actions = [item["action"] for item in (await editor_client.get(f"{API}/admin/audit")).json()["items"]]
    assert actions == ["PLACE_RESTORED", "PLACE_RETIRED"]


async def test_a_city_keeps_one_place(editor_client, imported):
    places = (await editor_client.get(f"{API}/admin/cities/lisbon/places")).json()
    results = []
    for place in places:
        _, tag = await place_with_etag(editor_client, place["id"])
        results.append((await patch_place(editor_client, {"status": "RETIRED"}, tag, place["id"])).status_code)
    assert results == [200, 200, 409]


# ------------------------------------------------------------------ versions and audit


async def test_an_edit_moves_the_public_etags(client, editor_client, imported):
    cities_tag = (await client.get(f"{API}/cities")).headers["etag"]
    lisbon_tag = (await client.get(f"{API}/cities/lisbon")).headers["etag"]
    kyoto_tag = (await client.get(f"{API}/cities/kyoto")).headers["etag"]

    _, etag = await city_with_etag(editor_client)
    await patch_city(editor_client, {"name": "Lisboa"}, etag)

    assert (await client.get(f"{API}/cities", headers={"If-None-Match": cities_tag})).status_code == 200
    assert (await client.get(f"{API}/cities/lisbon", headers={"If-None-Match": lisbon_tag})).status_code == 200
    assert (await client.get(f"{API}/cities/kyoto", headers={"If-None-Match": kyoto_tag})).status_code == 304


async def test_the_audit_log(editor_client, imported):
    _, etag = await city_with_etag(editor_client)
    await patch_city(editor_client, {"name": "Lisboa", "country": "Portugal"}, etag)
    await editor_client.post(f"{API}/admin/cities/lisbon/places", json=NEW_PLACE)
    _, kyoto_tag = await city_with_etag(editor_client, "kyoto")
    await patch_city(editor_client, {"name": "Kyōto"}, kyoto_tag, "kyoto")

    page = (await editor_client.get(f"{API}/admin/audit", params={"cityId": "lisbon"})).json()
    assert [item["action"] for item in page["items"]] == ["PLACE_CREATED", "CITY_UPDATED"]
    city_update = page["items"][1]
    # Only what changed: the country was already "Portugal".
    assert city_update["changes"] == {"name": {"from": "Lisbon", "to": "Lisboa"}}
    assert city_update["actor"]["name"] == "Eva Editor"
    assert city_update["cityVersion"] == 2
    assert page["items"][0]["placeId"] == "lx-factory"
    assert page["items"][0]["changes"]["name"] == {"from": None, "to": "LX Factory"}

    first = (await editor_client.get(f"{API}/admin/audit", params={"limit": 2})).json()
    assert len(first["items"]) == 2 and first["nextBefore"] is not None
    rest = (await editor_client.get(f"{API}/admin/audit", params={"before": first["nextBefore"]})).json()
    assert len(rest["items"]) == 1 and rest["nextBefore"] is None


async def test_edit_then_undo_gives_the_files_hash_back(editor_client, imported):
    """The database round-trips the content files: the hash an edit computes from the rows
    equals the hash the import computed from the YAML, once the edit is undone."""
    async with TestSessionLocal() as session:
        file_hash = await session.scalar(select(City.content_hash).where(City.id == "lisbon"))
    city, etag = await city_with_etag(editor_client)
    response = await patch_city(editor_client, {"name": "Lisboa"}, etag)
    response = await patch_city(editor_client, {"name": city["name"]}, response.headers["etag"])
    assert response.json()["version"] == city["version"] + 2
    async with TestSessionLocal() as session:
        assert await session.scalar(select(City.content_hash).where(City.id == "lisbon")) == file_hash


# ------------------------------------------------------------------ files vs database


async def test_the_import_skips_a_city_an_editor_changed(client, editor_client, imported):
    _, etag = await city_with_etag(editor_client)
    await patch_city(editor_client, {"name": "Lisboa"}, etag)

    result = await import_catalog()  # a deploy: the file still says "Lisbon"
    assert result.skipped_cities == ["lisbon"]
    assert (await client.get(f"{API}/cities/lisbon")).json()["name"] == "Lisboa"

    async with TestSessionLocal() as session:
        from app.services.catalog_import import import_content

        forced = await import_content(session, real_content(), force=True)
    assert forced.updated_cities == ["lisbon"]
    city, _ = await city_with_etag(editor_client)
    assert (city["name"], city["editedAt"]) == ("Lisbon", None)


# ------------------------------------------------------------------ the jobs


async def test_an_edit_and_its_build_job(client, editor_client, imported, worker_ctx, pack_dir):
    await refresh_packs(worker_ctx)  # every city's first pack
    before = (await client.get(f"{API}/packs/manifest")).json()

    _, etag = await city_with_etag(editor_client)
    await patch_city(editor_client, {"name": "Lisboa"}, etag)
    assert await build_pack(worker_ctx, "lisbon") == f"lisbon v2: {_gzip_size(pack_dir, 'lisbon', 2)} bytes"
    assert await build_pack(worker_ctx, "lisbon") == "lisbon: already current"

    after = (await client.get(f"{API}/packs/manifest")).json()
    old = {entry["cityId"]: entry for entry in before["packs"]}
    new = {entry["cityId"]: entry for entry in after["packs"]}
    assert new["lisbon"]["version"] == 2 and new["lisbon"]["url"] != old["lisbon"]["url"]
    assert new["kyoto"] == old["kyoto"]
    city, _ = await city_with_etag(editor_client)
    assert city["pack"]["version"] == 2


def _gzip_size(pack_dir, city_id: str, version: int) -> int:
    newest = max(pack_dir.glob(f"{city_id}.*.json.gz"), key=lambda path: path.stat().st_mtime_ns)
    return newest.stat().st_size


async def test_refresh_packs_catches_a_missed_build(editor_client, imported, worker_ctx, recorded_jobs):
    """Redis was down when the editor saved: the hourly refresh builds it anyway."""
    assert await refresh_packs(worker_ctx) == "8 built, 0 old file(s) removed"
    _, etag = await city_with_etag(editor_client)
    await patch_city(editor_client, {"name": "Lisboa"}, etag)
    assert await refresh_packs(worker_ctx) == "1 built, 0 old file(s) removed"
    assert await refresh_packs(worker_ctx) == "0 built, 0 old file(s) removed"


async def test_an_edit_copied_into_the_file_hands_the_city_back(client, editor_client, imported):
    """The usual workflow: an editor fixes Lisbon live, a developer copies the fix into lisbon.yaml."""
    _, etag = await city_with_etag(editor_client)
    await patch_city(editor_client, {"name": "Lisboa"}, etag)
    version = (await city_with_etag(editor_client))[0]["version"]

    cities = []
    for city in real_content().cities:
        if city.id == "lisbon":
            city = city.model_copy(update={"name": "Lisboa"})
        cities.append(city)

    result = await import_catalog(Content(cities=cities))
    assert result.released_cities == ["lisbon"] and result.skipped_cities == []
    assert not result.changed  # same content: no new version, no new pack
    city, _ = await city_with_etag(editor_client)
    assert (city["version"], city["editedAt"]) == (version, None)

    # From now on the file is in charge: its next change is imported.
    result = await import_catalog()
    assert result.updated_cities == ["lisbon"]
    assert (await client.get(f"{API}/cities/lisbon")).json()["name"] == "Lisbon"
