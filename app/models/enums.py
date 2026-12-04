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
    """What a change_log row is about (Phase 3): the three kinds of personal data that sync."""

    SAVED_PLACE = "SAVED_PLACE"
    TRIP = "TRIP"
    STOP = "STOP"


class OperationStatus(StrEnum):
    """The outcome of one pushed operation (Phase 3)."""

    APPLIED = "APPLIED"
    REJECTED = "REJECTED"
