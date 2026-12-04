"""
The WORDS of a trip's activity (Phase 4): one sentence per row, and the
one-line summary a push carries. Pure functions: no database, easy to test.

    describe(STOP_ADDED, "Ali", {"placeName": "Belém Tower"})  -> "Ali added Belém Tower"
    push_body(rows of Ali and Omar, 5 of them)                  -> "Ali and Omar made 5 changes"

WHY THE SERVER WRITES THE SENTENCE. The push needs it (a notification is
text), and the iOS app, which has no push, shows the same list in the
trip's Activity screen. One wording for both apps and the push, instead
of three copies to keep identical. The response ALSO carries `kind` and
`data`, so an app can show an icon per kind or link to the stop.
"""

from dataclasses import dataclass
from datetime import date

from app.domain.trip_days import format_date_range
from app.models.enums import ActivityKind

FORMER_MEMBER = "A former member"

ROLE_WORDS = {"OWNER": "owner", "EDITOR": "editor", "VIEWER": "viewer"}


@dataclass(frozen=True)
class ActivityLine:
    kind: ActivityKind
    actor_name: str | None  # None: the account was deleted
    data: dict


def describe(kind: ActivityKind, actor_name: str | None, data: dict) -> str:
    actor = actor_name or FORMER_MEMBER
    place = data.get("placeName", "a place")
    member = data.get("memberName", "someone")
    role = ROLE_WORDS.get(data.get("role", ""), "member")

    if kind == ActivityKind.TRIP_CREATED:
        return f"{actor} created the trip"
    if kind == ActivityKind.TRIP_RENAMED:
        return f"{actor} renamed the trip to “{data.get('title', '')}”"
    if kind == ActivityKind.TRIP_DELETED:
        return f"{actor} deleted the trip"
    if kind == ActivityKind.STOP_ADDED:
        return f"{actor} added {place}"
    if kind == ActivityKind.STOP_MOVED:
        return f"{actor} moved {place}"
    if kind == ActivityKind.STOP_VISITED:
        return f"{actor} visited {place}"
    if kind == ActivityKind.STOP_UNVISITED:
        return f"{actor} marked {place} as not visited"
    if kind == ActivityKind.STOP_REMOVED:
        return f"{actor} removed {place}"
    if kind == ActivityKind.MEMBER_JOINED:
        return f"{actor} joined as {role}"
    if kind == ActivityKind.MEMBER_LEFT:
        if data.get("reason") == "ACCOUNT_DELETED":
            return f"{actor} deleted their account and left"
        return f"{actor} left the trip"
    if kind == ActivityKind.MEMBER_REMOVED:
        return f"{actor} removed {member}"
    if kind == ActivityKind.ROLE_CHANGED:
        return f"{actor} made {member} {_with_article(role)}"
    if kind == ActivityKind.OWNER_CHANGED:
        if data.get("reason") == "ACCOUNT_DELETED":
            return f"{member} is now the owner (the previous owner deleted their account)"
        return f"{actor} made {member} the owner"
    # Phase 5: planning.
    if kind == ActivityKind.TRIP_DATES_CHANGED:
        if "startDate" not in data:
            return f"{actor} removed the trip's dates"
        start = date.fromisoformat(data["startDate"])
        end = date.fromisoformat(data["endDate"])
        return f"{actor} set the dates to {format_date_range(start, end)}"
    if kind == ActivityKind.STOP_SCHEDULED:
        if data.get("dayIndex") is None:
            return f"{actor} unscheduled {place}"
        return f"{actor} moved {place} to day {data['dayIndex']}"
    if kind == ActivityKind.STOP_NOTE_CHANGED:
        if data.get("removed"):
            return f"{actor} removed the note on {place}"
        return f"{actor} edited the note on {place}"
    return f"{actor} changed the trip"


def _with_article(word: str) -> str:
    if word[:1] in ("a", "e", "i", "o", "u"):
        return f"an {word}"
    return f"a {word}"


def names_in_order(lines: list[ActivityLine]) -> list[str]:
    """Each actor once, in the order they first acted."""
    names = []
    for line in lines:
        name = line.actor_name or FORMER_MEMBER
        if name not in names:
            names.append(name)
    return names


def join_names(names: list[str]) -> str:
    """["Ali"] -> "Ali"; ["Ali", "Omar"] -> "Ali and Omar"; 4 names -> "Ali, Omar and 2 others"."""
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    others = len(names) - 2
    if others == 1:
        return f"{names[0]}, {names[1]} and 1 other"
    return f"{names[0]}, {names[1]} and {others} others"


def push_body(lines: list[ActivityLine]) -> str:
    """
    The text of ONE coalesced push. One change: its sentence. Several: who
    and how many ("Ali made 3 changes"), because a push that lists 12 edits
    is cut off by the phone anyway; the Activity screen has the details.
    """
    if len(lines) == 1:
        line = lines[0]
        return describe(line.kind, line.actor_name, line.data)
    who = join_names(names_in_order(lines))
    return f"{who} made {len(lines)} changes"
