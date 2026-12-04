"""
Enums shared by the models, the schemas and the content files.

StrEnum: each member IS a string ("MUSEUM"), so it serializes to JSON and
compares with plain strings without any conversion.

ON THE WIRE: UPPER_CASE, as in every earlier project. The Android app
already uses these exact names (PlaceCategory.MUSEUM). The iOS app stores
lower-case raw values ("museum") but parses with `.lowercased()`, so it reads
"MUSEUM" without any change.

Kotlin analogy: `enum class PlaceCategory { LANDMARK, MUSEUM, ... }`.
"""

from enum import StrEnum


class PlaceCategory(StrEnum):
    """The six categories both apps already have (the filter chips on Places)."""

    LANDMARK = "LANDMARK"
    MUSEUM = "MUSEUM"
    FOOD = "FOOD"
    NATURE = "NATURE"
    SHOPPING = "SHOPPING"
    CULTURE = "CULTURE"


class CatalogStatus(StrEnum):
    """
    A city or place is never DELETED from the database, only RETIRED.

    Why? From Phase 3, travellers save places and put them in trips. If an
    editor removes "Le Comptoir Bistro" (it closed), a DELETE would either
    fail (foreign keys) or erase it from everybody's trip. RETIRED hides it
    from the catalog, while trips and saved places keep showing it ("no
    longer listed"). DevJourney's retired topics work the same way.
    """

    ACTIVE = "ACTIVE"
    RETIRED = "RETIRED"


class DistanceUnit(StrEnum):
    """km or miles, an ACCOUNT setting (the New York traveller wants miles on every phone)."""

    KM = "KM"
    MI = "MI"


class UserRole(StrEnum):
    """
    Who may do what. Everyone signs up as a TRAVELLER. The other two roles
    are used from Phase 6 (catalog editing) and Phase 7 (approving imported
    places); they exist from the start so the column never has to be added
    to a full table later.
      TRAVELLER  the apps: their own saved places and trips
      EDITOR     + edits cities and places, reviews imported places
      ADMIN      + changes roles, starts imports
    """

    TRAVELLER = "TRAVELLER"
    EDITOR = "EDITOR"
    ADMIN = "ADMIN"


class Platform(StrEnum):
    """Which app an installation is (app/models/device.py)."""

    ANDROID = "ANDROID"
    IOS = "IOS"


class ChangeEntity(StrEnum):
    """
    What a change_log row is about.
      SAVED_PLACE, TRIP, STOP   Phase 3: a traveller's own data
      MEMBER                    Phase 4: someone joined / left / changed role in a trip
                                (a trip-scope row: every member pulls it)
      TRIP_ACCESS               Phase 4: YOUR access to a trip changed (joined, removed,
                                new role). A user-scope row. It never reaches a phone as
                                itself: the pull turns it into the whole trip (you joined)
                                or the trip's removal (you left). See app/services/sync_pull.py.
    """

    SAVED_PLACE = "SAVED_PLACE"
    TRIP = "TRIP"
    STOP = "STOP"
    MEMBER = "MEMBER"
    TRIP_ACCESS = "TRIP_ACCESS"


class OperationStatus(StrEnum):
    """The outcome of one pushed operation (Phase 3)."""

    APPLIED = "APPLIED"
    REJECTED = "REJECTED"


class TripRole(StrEnum):
    """
    What a member may do with a SHARED trip (Phase 4). Checked in one place:
    app/services/trip_access.py.
      OWNER   everything: edit, delete the trip, invite, change roles, remove people.
              Exactly one per trip (a partial unique index, app/models/sharing.py).
      EDITOR  edit the trip and its stops; leave.
      VIEWER  read it, pull it, see its activity; leave.
    """

    OWNER = "OWNER"
    EDITOR = "EDITOR"
    VIEWER = "VIEWER"


class ActivityKind(StrEnum):
    """
    One line of a trip's history (Phase 4): "Ali added Belém Tower".
    The wording lives in app/domain/activity.py.
    """

    TRIP_CREATED = "TRIP_CREATED"
    TRIP_RENAMED = "TRIP_RENAMED"
    TRIP_DELETED = "TRIP_DELETED"
    STOP_ADDED = "STOP_ADDED"
    STOP_MOVED = "STOP_MOVED"
    STOP_VISITED = "STOP_VISITED"
    STOP_UNVISITED = "STOP_UNVISITED"
    STOP_REMOVED = "STOP_REMOVED"
    MEMBER_JOINED = "MEMBER_JOINED"
    MEMBER_LEFT = "MEMBER_LEFT"
    MEMBER_REMOVED = "MEMBER_REMOVED"
    ROLE_CHANGED = "ROLE_CHANGED"
    OWNER_CHANGED = "OWNER_CHANGED"
    # Phase 5: trip planning.
    TRIP_DATES_CHANGED = "TRIP_DATES_CHANGED"
    STOP_SCHEDULED = "STOP_SCHEDULED"  # moved to a day, or back to "not scheduled"
    STOP_NOTE_CHANGED = "STOP_NOTE_CHANGED"


class AuditAction(StrEnum):
    """What an editor did to the catalog (Phase 6, app/models/catalog_admin.py)."""

    CITY_UPDATED = "CITY_UPDATED"
    PLACE_CREATED = "PLACE_CREATED"
    PLACE_UPDATED = "PLACE_UPDATED"
    PLACE_RETIRED = "PLACE_RETIRED"
    PLACE_RESTORED = "PLACE_RESTORED"


class PlaceSource(StrEnum):
    """
    Where a place's data came from (Phase 7).
      MANUAL  written by the team (the content files, the admin API)
      OSM     imported from OpenStreetMap. Its licence (ODbL) asks for
              credit, so the API sends `attribution` with these places
              and the apps show it.
    """

    MANUAL = "MANUAL"
    OSM = "OSM"


class ImportStatus(StrEnum):
    """
    One OpenStreetMap import run of one city (Phase 7, app/services/ingestion.py).
      QUEUED     asked for, waiting for the worker
      RUNNING    a worker holds its LEASE (heartbeat_at): fetching, then staging
      SUCCEEDED  every candidate staged and checked for duplicates
      FAILED     OpenStreetMap kept failing (after the retries); `error` says why
    A RUNNING run whose worker died keeps its status: once its lease is
    stale, the next attempt takes it over and finishes it.
    """

    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class CandidateStatus(StrEnum):
    """
    A place found in OpenStreetMap, waiting for an editor (Phase 7).
      NEW        nothing like it in the catalog
      DUPLICATE  a catalog place with a similar name within 150 m (matched_place_id)
      APPROVED   an editor made it a catalog place (matched_place_id = the new place)
      REJECTED   an editor said no: later imports leave it rejected
      MERGED     an editor said "this is that existing place": the place is
                 now linked to the OpenStreetMap element (places.osm_ref)
    Only NEW and DUPLICATE are open; the other three are decisions, and an
    import never changes a decision.
    """

    NEW = "NEW"
    DUPLICATE = "DUPLICATE"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    MERGED = "MERGED"
