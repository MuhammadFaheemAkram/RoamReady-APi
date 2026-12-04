"""
PATCH /me and GET / PATCH /settings: the traveller's account settings
(home time zone, distance unit) and the null rules.
"""

from tests.conftest import API


async def test_update_my_name(user_client):
    response = await user_client.patch(f"{API}/me", json={"name": "  Sara A.  "})
    assert response.status_code == 200
    assert response.json()["name"] == "Sara A."
    assert (await user_client.get(f"{API}/me")).json()["name"] == "Sara A."


async def test_name_is_validated_and_email_cannot_change(user_client):
    assert (await user_client.patch(f"{API}/me", json={"name": "S"})).status_code == 422
    assert (await user_client.patch(f"{API}/me", json={"name": "Sara", "email": "x@example.com"})).status_code == 422


async def test_default_settings(user_client):
    response = await user_client.get(f"{API}/settings")
    assert response.status_code == 200
    assert response.json() == {"timeZone": "UTC", "distanceUnit": "KM", "collaboratorAlerts": True, "tripReminders": True}


async def test_settings_need_a_login(client):
    assert (await client.get(f"{API}/settings")).status_code == 401
    assert (await client.patch(f"{API}/settings", json={"distanceUnit": "MI", "collaboratorAlerts": True, "tripReminders": True})).status_code == 401


async def test_patch_changes_only_what_was_sent(user_client):
    response = await user_client.patch(f"{API}/settings", json={"distanceUnit": "MI", "collaboratorAlerts": True, "tripReminders": True})
    assert response.status_code == 200
    assert response.json() == {"timeZone": "UTC", "distanceUnit": "MI", "collaboratorAlerts": True, "tripReminders": True}

    response = await user_client.patch(f"{API}/settings", json={"timeZone": "America/New_York"})
    assert response.json() == {"timeZone": "America/New_York", "distanceUnit": "MI", "collaboratorAlerts": True, "tripReminders": True}  # the unit is still there

    # An empty PATCH changes nothing (and is not an error).
    response = await user_client.patch(f"{API}/settings", json={})
    assert response.json() == {"timeZone": "America/New_York", "distanceUnit": "MI", "collaboratorAlerts": True, "tripReminders": True}


async def test_settings_are_per_user(user_client, other_client):
    await user_client.patch(f"{API}/settings", json={"distanceUnit": "MI", "collaboratorAlerts": True, "tripReminders": True})
    assert (await other_client.get(f"{API}/settings")).json()["distanceUnit"] == "KM"


async def test_bad_values_are_refused(user_client):
    for body in (
        {"timeZone": "Mars/Olympus"},
        {"distanceUnit": "FEET"},
        {"distanceUnit": "km"},  # UPPER_CASE on the wire, like every enum
        {"theme": "DARK"},  # the theme is a device setting: not here
        {"cacheExpirationHours": 24},  # nor is the cache expiry
    ):
        response = await user_client.patch(f"{API}/settings", json=body)
        assert response.status_code == 422, body
        assert response.json()["code"] == "VALIDATION_ERROR"


async def test_null_is_refused(user_client):
    for field in ("timeZone", "distanceUnit"):
        response = await user_client.patch(f"{API}/settings", json={field: None})
        assert response.status_code == 422, field
        assert response.json()["errors"][0]["field"] == field
    # Nothing was erased.
    assert (await user_client.get(f"{API}/settings")).json() == {"timeZone": "UTC", "distanceUnit": "KM", "collaboratorAlerts": True, "tripReminders": True}
