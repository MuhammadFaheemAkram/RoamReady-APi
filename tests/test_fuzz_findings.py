"""
Phase 8: what Schemathesis found (scripts/fuzz_api.py), kept as regular
tests so it can't come back. docs/PHASE_8_SUMMARY.md has the whole list.
"""

import json
import uuid

import pytest

from app.api.params import BIGINT_MAX
from app.main import app
from tests.conftest import API

TOO_BIG = BIGINT_MAX + 1  # 9223372036854775808: one more than PostgreSQL's BIGINT holds


# ------------------------------------------------------------------ 500s


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", f"/admin/imports/{TOO_BIG}"),
        ("GET", f"/admin/candidates/{TOO_BIG}"),
        ("POST", f"/admin/candidates/{TOO_BIG}/reject"),
        ("POST", f"/admin/candidates/{TOO_BIG}/merge"),
        ("GET", f"/admin/candidates?before={TOO_BIG}"),
        ("GET", f"/admin/audit?before={TOO_BIG}"),
    ],
)
async def test_an_id_bigger_than_bigint_is_a_422_not_a_500(admin_client, imported, method, path):
    response = await admin_client.request(method, f"{API}{path}", json={} if method == "POST" else None)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_ERROR"
    # The largest one that fits is just "not found".
    if "?" not in path:
        fits = path.replace(str(TOO_BIG), str(BIGINT_MAX))
        assert (await admin_client.request(method, f"{API}{fits}", json={} if method == "POST" else None)).status_code == 404


async def test_the_activity_page_too(user_client):
    response = await user_client.get(f"{API}/me/trips/{uuid.uuid4()}/activity", params={"before": TOO_BIG})
    assert response.status_code == 422


# ------------------------------------------------------------------ lax input


async def test_a_boolean_setting_is_a_boolean(user_client):
    response = await user_client.patch(f"{API}/settings", json={"tripReminders": 0})
    assert response.status_code == 422  # before: quietly read as false
    assert (await user_client.patch(f"{API}/settings", json={"tripReminders": False})).status_code == 200


@pytest.mark.parametrize(
    "operation",
    [
        {"type": "SET_STOP_VISITED", "stopId": str(uuid.uuid4()), "visited": 1},
        {"type": "SET_STOP_VISITED", "stopId": str(uuid.uuid4()), "visited": True, "visitedAt": 0},
        {"type": "SET_STOP_VISITED", "stopId": str(uuid.uuid4()), "visited": True, "visitedAt": "1764766800"},
        {"type": "SET_TRIP_DATES", "tripId": str(uuid.uuid4()), "startDate": 0, "endDate": 0},
        {"type": "ADD_STOP", "stopId": str(uuid.uuid4()), "tripId": str(uuid.uuid4()), "placeId": "belem-tower", "sortKey": "V-"},
    ],
)
async def test_a_push_refuses_numbers_for_booleans_and_times(user_client, operation):
    response = await user_client.post(f"{API}/me/sync/push", json={"operations": [{"opId": str(uuid.uuid4()), **operation}]})
    assert response.status_code == 422, response.text


async def test_a_coordinate_is_a_number_not_false(editor_client, imported):
    current = await editor_client.get(f"{API}/admin/places/time-out-market")
    response = await editor_client.patch(
        f"{API}/admin/places/time-out-market", json={"longitude": False}, headers={"If-Match": current.headers["ETag"]}
    )
    assert response.status_code == 422  # before: 0.0, a place in the Gulf of Guinea (then the content rules)
    assert response.json()["code"] == "VALIDATION_ERROR"


async def test_an_image_url_is_printable_ascii(editor_client, imported):
    current = await editor_client.get(f"{API}/admin/places/time-out-market")
    headers = {"If-Match": current.headers["ETag"]}
    odd = await editor_client.patch(f"{API}/admin/places/time-out-market", json={"imageUrl": "https://x\u0085y"}, headers=headers)
    assert odd.status_code == 422  # U+0085 is whitespace to Python, not to the schema's regex: now refused by both
    encoded = await editor_client.patch(
        f"{API}/admin/places/time-out-market", json={"imageUrl": "https://images.example.com/caf%C3%A9.jpg"}, headers=headers
    )
    assert encoded.status_code == 200


async def test_search_documents_its_real_limit(client, imported):
    parameter = next(item for item in app.openapi()["paths"][f"{API}/search"]["get"]["parameters"] if item["name"] == "q")
    assert parameter["schema"]["maxLength"] == 100
    assert (await client.get(f"{API}/search", params={"q": "a" * 101})).status_code == 422


# ------------------------------------------------------------------ the schema is the contract


def test_the_schema_documents_the_real_rules():
    schema = app.openapi()
    # FastAPI's default 422 body ({"detail": [...]}) is gone everywhere, the file route too.
    assert "HTTPValidationError" not in schema["components"]["schemas"]
    # Constraints written as minimum / maximum, never as raw "ge" / "le" (a validator before
    # Field(ge=...) in an Annotated used to make Pydantic write those; no client reads them).
    text = json.dumps(schema)
    assert '"ge":' not in text and '"le":' not in text

    paths = schema["paths"]
    redirect = paths[f"{API}/packs/{{city_id}}"]["get"]["responses"]
    assert sorted(redirect) == ["302", "404", "422", "503"]
    assert "content" not in redirect["302"]  # a redirect has no JSON body
    pack_file = paths["/static/packs/{file_name}"]["get"]["responses"]
    assert sorted(pack_file) == ["200", "404", "422"]
    assert list(pack_file["200"]["content"]) == ["application/gzip"]

    add_stop = schema["components"]["schemas"]["AddStopOp"]["properties"]["sortKey"]
    assert add_stop["pattern"] == "^[0-9A-Za-z]{0,63}[1-9A-Za-z]$" and add_stop["maxLength"] == 64
    settings_update = schema["components"]["schemas"]["SettingsUpdate"]["properties"]["tripReminders"]
    assert settings_update["type"] == "boolean"
