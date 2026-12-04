"""The words of trip activity and pushes (app/domain/activity.py): pure functions."""

import pytest

from app.domain.activity import ActivityLine, describe, join_names, push_body
from app.models.enums import ActivityKind


@pytest.mark.parametrize(
    "kind,data,expected",
    [
        (ActivityKind.TRIP_CREATED, {}, "Ali created the trip"),
        (ActivityKind.TRIP_RENAMED, {"title": "Lisbon"}, "Ali renamed the trip to “Lisbon”"),
        (ActivityKind.STOP_ADDED, {"placeName": "Belém Tower"}, "Ali added Belém Tower"),
        (ActivityKind.STOP_UNVISITED, {"placeName": "Belém Tower"}, "Ali marked Belém Tower as not visited"),
        (ActivityKind.MEMBER_JOINED, {"role": "EDITOR"}, "Ali joined as editor"),
        (ActivityKind.ROLE_CHANGED, {"memberName": "Omar", "role": "EDITOR"}, "Ali made Omar an editor"),
        (ActivityKind.ROLE_CHANGED, {"memberName": "Omar", "role": "VIEWER"}, "Ali made Omar a viewer"),
        (ActivityKind.OWNER_CHANGED, {"memberName": "Omar"}, "Ali made Omar the owner"),
        (ActivityKind.MEMBER_LEFT, {"reason": "ACCOUNT_DELETED"}, "Ali deleted their account and left"),
    ],
)
def test_describe(kind, data, expected):
    assert describe(kind, "Ali", data) == expected


def test_a_deleted_account_has_no_name():
    assert describe(ActivityKind.STOP_ADDED, None, {"placeName": "Belém Tower"}) == "A former member added Belém Tower"


def test_join_names():
    assert join_names(["Ali"]) == "Ali"
    assert join_names(["Ali", "Omar"]) == "Ali and Omar"
    assert join_names(["Ali", "Omar", "Sara"]) == "Ali, Omar and 1 other"
    assert join_names(["Ali", "Omar", "Sara", "Zoe"]) == "Ali, Omar and 2 others"


def test_push_body_one_or_many():
    one = ActivityLine(ActivityKind.STOP_VISITED, "Ali", {"placeName": "Belém Tower"})
    assert push_body([one]) == "Ali visited Belém Tower"
    other = ActivityLine(ActivityKind.STOP_ADDED, "Omar", {"placeName": "Gulbenkian"})
    assert push_body([one, other, one]) == "Ali and Omar made 3 changes"
