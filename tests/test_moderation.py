"""
The moderation queue (Phase 7): approve, reject, merge, and what each does
to the public catalog, the versions, the audit log and the packs.
"""

import asyncio
import gzip
import json

from app.domain.content import Content, PlaceContent
from app.domain.osm import OSM_ATTRIBUTION
from app.models import PlaceCandidate, PlaceSource
from app.services.pack_builder import build_city_pack
from tests.conftest import API, TestSessionLocal, import_catalog, real_content
from tests.osm_support import GARDEN_REF, MERCADO_REF, PASTRY_REF, TOWER_REF, import_city

APPROVAL = {
    "description": "A riverside garden by the Tagus, built for the 1940 Portuguese World Exhibition.",
    "imageUrl": "https://images.example.com/vasco-da-gama-garden.jpg",
    "rating": 4.2,
}


async def candidate_id(editor_client, osm_ref: str) -> int:
    page = (await editor_client.get(f"{API}/admin/candidates", params={"cityId": "lisbon", "limit": 100})).json()
    for item in page["items"]:
        if item["osmRef"] == osm_ref:
            return item["id"]
    raise AssertionError(f"no candidate {osm_ref}")


async def approve(editor_client, osm_ref: str, body: dict | None = None):
    identifier = await candidate_id(editor_client, osm_ref)
    return await editor_client.post(f"{API}/admin/candidates/{identifier}/approve", json=body or APPROVAL)


# ------------------------------------------------------------------ the queue


async def test_the_queue(user_client, editor_client, imported, worker_ctx):
    await import_city(worker_ctx)
    assert (await user_client.get(f"{API}/admin/candidates")).status_code == 403

    duplicates = (await editor_client.get(f"{API}/admin/candidates", params={"status": "DUPLICATE"})).json()["items"]
    assert len(duplicates) == 1
    tower = duplicates[0]
    assert tower["osmUrl"] == "https://www.openstreetmap.org/way/24341353"
    assert tower["match"]["placeId"] == "belem-tower" and tower["match"]["name"] == "Belém Tower"
    assert tower["match"]["similarity"] == 0.8 and tower["match"]["distanceM"] == 7
    assert tower["tags"]["name"] == "Torre de Belém"

    first = (await editor_client.get(f"{API}/admin/candidates", params={"status": "NEW", "limit": 5})).json()
    assert len(first["items"]) == 5 and first["nextBefore"] == first["items"][-1]["id"]
    rest = (await editor_client.get(f"{API}/admin/candidates", params={"status": "NEW", "before": first["nextBefore"]})).json()
    assert len(rest["items"]) == 7 and rest["nextBefore"] is None


# ------------------------------------------------------------------ approve


async def test_approve_makes_a_credited_place(client, editor_client, imported, worker_ctx, recorded_jobs):
    await import_city(worker_ctx)
    recorded_jobs.jobs.clear()
    response = await approve(editor_client, GARDEN_REF)
    assert response.status_code == 200, response.text
    result = response.json()
    place = result["place"]
    assert place["id"] == "vasco-da-gama-garden"  # suggested from the name
    assert (place["source"], place["osmRef"], place["category"]) == ("OSM", GARDEN_REF, "NATURE")
    assert result["candidate"]["status"] == "APPROVED"
    assert result["candidate"]["match"]["placeId"] == "vasco-da-gama-garden"
    assert result["candidate"]["reviewedBy"]["name"] == "Eva Editor"

    # Public: listed, and credited (ODbL). The team's places aren't.
    public = (await client.get(f"{API}/places/vasco-da-gama-garden")).json()
    assert public["attribution"] == OSM_ATTRIBUTION == "© OpenStreetMap contributors"
    assert (await client.get(f"{API}/places/belem-tower")).json()["attribution"] is None

    # A catalog edit like any other: a new version, an audit row, a pack build.
    lisbon = (await client.get(f"{API}/cities/lisbon")).json()
    assert (lisbon["version"], lisbon["placeCount"]) == (2, 4)
    audit = (await editor_client.get(f"{API}/admin/audit")).json()["items"][0]
    assert audit["action"] == "PLACE_CREATED" and audit["changes"]["osm_ref"] == {"from": None, "to": GARDEN_REF}
    assert recorded_jobs.job_ids() == ["pack:lisbon:v2"]


async def test_an_approved_place_is_in_the_pack_with_its_credit(editor_client, imported, worker_ctx, pack_dir):
    await import_city(worker_ctx)
    await approve(editor_client, GARDEN_REF)
    async with TestSessionLocal() as session:
        build = await build_city_pack(session, "lisbon")
    pack = json.loads(gzip.decompress((pack_dir / build.file_name).read_bytes()))
    credits = {item["id"]: item["attribution"] for item in pack["places"]}
    assert credits["vasco-da-gama-garden"] == OSM_ATTRIBUTION and credits["belem-tower"] is None


async def test_approve_needs_what_osm_doesnt_have(editor_client, imported, worker_ctx):
    await import_city(worker_ctx)
    response = await approve(editor_client, GARDEN_REF, {"rating": 4.0})
    assert response.status_code == 422
    missing = {error["field"] for error in response.json()["errors"]}
    assert {"description", "imageUrl"} <= missing


async def test_one_decision_per_candidate(editor_client, imported, worker_ctx):
    await import_city(worker_ctx)
    identifier = await candidate_id(editor_client, GARDEN_REF)
    url = f"{API}/admin/candidates/{identifier}"
    results = await asyncio.gather(
        editor_client.post(f"{url}/approve", json=APPROVAL),
        editor_client.post(f"{url}/approve", json=APPROVAL),
    )
    assert sorted(response.status_code for response in results) == [200, 409]
    later = await editor_client.post(f"{url}/reject", json={})
    assert later.status_code == 409 and later.json()["code"] == "CANDIDATE_ALREADY_REVIEWED"


async def test_a_duplicate_is_not_approved_by_accident(editor_client, imported, worker_ctx):
    await import_city(worker_ctx)
    response = await approve(editor_client, TOWER_REF)
    assert response.status_code == 409 and response.json()["code"] == "CANDIDATE_IS_DUPLICATE"
    assert "belem-tower" in response.json()["detail"]


async def test_the_content_rules_still_apply(client, editor_client, imported, worker_ctx):
    await import_city(worker_ctx)
    # The same spot as belem-tower: refused, and the whole transaction with it.
    on_top = {**APPROVAL, "id": "pasteis-de-belem"}
    identifier = await candidate_id(editor_client, PASTRY_REF)
    async with TestSessionLocal() as session:
        candidate = await session.get(PlaceCandidate, identifier)
        candidate.latitude, candidate.longitude = 38.69161, -9.21601
        await session.commit()
    response = await editor_client.post(f"{API}/admin/candidates/{identifier}/approve", json=on_top)
    assert response.status_code == 422 and response.json()["code"] == "CONTENT_RULES"
    assert "apart: copied coordinates?" in response.json()["errors"][0]["message"]
    assert (await editor_client.get(f"{API}/admin/candidates/{identifier}")).json()["status"] == "NEW"
    assert (await client.get(f"{API}/places/pasteis-de-belem")).status_code == 404

    taken = await approve(editor_client, GARDEN_REF, {**APPROVAL, "id": "belem-tower"})
    assert taken.status_code == 409 and taken.json()["code"] == "PLACE_ID_TAKEN"


# ------------------------------------------------------------------ reject and merge


async def test_reject(editor_client, imported, worker_ctx):
    await import_city(worker_ctx)
    identifier = await candidate_id(editor_client, PASTRY_REF)
    response = await editor_client.post(
        f"{API}/admin/candidates/{identifier}/reject", json={"note": "A shop: food tips go in the city's tips"}
    )
    candidate = response.json()["candidate"]
    assert (candidate["status"], candidate["note"], candidate["match"]) == (
        "REJECTED",
        "A shop: food tips go in the city's tips",
        None,
    )


async def test_merge_the_duplicate(client, editor_client, imported, worker_ctx, recorded_jobs):
    await import_city(worker_ctx)
    recorded_jobs.jobs.clear()
    identifier = await candidate_id(editor_client, TOWER_REF)
    response = await editor_client.post(f"{API}/admin/candidates/{identifier}/merge", json={})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["candidate"]["status"] == "MERGED"
    # Linked, but the data is still ours: still MANUAL, no OSM credit.
    assert (result["place"]["id"], result["place"]["osmRef"], result["place"]["source"]) == ("belem-tower", TOWER_REF, "MANUAL")
    assert (await client.get(f"{API}/places/belem-tower")).json()["attribution"] is None
    assert recorded_jobs.job_ids() == ["pack:lisbon:v2"]

    # Next week's import knows it: still MERGED, counted as decided.
    run = await import_city(worker_ctx)
    assert run.stats["decided"] == 1 and run.stats["duplicates"] == 0


async def test_merge_what_the_rule_missed(editor_client, imported, worker_ctx):
    """Mercado da Ribeira is the building Time Out Market is in: the editor knows, the rule didn't."""
    await import_city(worker_ctx)
    identifier = await candidate_id(editor_client, MERCADO_REF)
    url = f"{API}/admin/candidates/{identifier}/merge"
    missing = await editor_client.post(url, json={})
    assert missing.status_code == 422 and missing.json()["code"] == "MERGE_TARGET_REQUIRED"
    response = await editor_client.post(url, json={"placeId": "time-out-market", "note": "Same building"})
    assert response.json()["place"]["osmRef"] == MERCADO_REF

    # One OSM element per place, and one place per element.
    tower = await candidate_id(editor_client, TOWER_REF)
    clash = await editor_client.post(f"{API}/admin/candidates/{tower}/merge", json={"placeId": "time-out-market"})
    assert clash.status_code == 409 and clash.json()["code"] == "PLACE_ALREADY_LINKED"


async def test_a_new_osm_link_is_found_by_its_ref(editor_client, imported, worker_ctx):
    """A place linked in the content files: its element is a duplicate whatever its name."""
    cities = []
    for city in real_content().cities:
        if city.id == "lisbon":
            places = [
                place.model_copy(update={"osm_ref": MERCADO_REF}) if place.id == "time-out-market" else place
                for place in city.places
            ]
            city = city.model_copy(update={"places": places})
        cities.append(city)
    await import_catalog(Content(cities=cities))
    await import_city(worker_ctx)
    page = (await editor_client.get(f"{API}/admin/candidates", params={"status": "DUPLICATE"})).json()["items"]
    matches = {item["osmRef"]: (item["match"]["placeId"], item["match"]["similarity"]) for item in page}
    assert matches[MERCADO_REF] == ("time-out-market", 1.0)


# ------------------------------------------------------------------ the files


async def test_an_approved_place_copied_into_the_file(editor_client, imported, worker_ctx):
    """The Phase 6 rule still holds: once the YAML says what the database says, the file is in charge again."""
    await import_city(worker_ctx)
    place = (await approve(editor_client, GARDEN_REF)).json()["place"]
    cities = []
    for city in real_content().cities:
        if city.id == "lisbon":
            new_place = PlaceContent(
                id=place["id"],
                name=place["name"],
                description=place["description"],
                category=place["category"],
                image_url=place["imageUrl"],
                rating=place["rating"],
                latitude=place["latitude"],
                longitude=place["longitude"],
                source=PlaceSource.OSM,
                osm_ref=GARDEN_REF,
            )
            city = city.model_copy(update={"places": [*city.places, new_place]})
        cities.append(city)
    result = await import_catalog(Content(cities=cities))
    assert result.released_cities == ["lisbon"] and not result.changed
