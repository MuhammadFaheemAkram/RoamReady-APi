"""
FastAPI dependencies (dependency injection), carried over from DevJourney.

    Authorization: Bearer <token>
        -> get_current_user()   401 no/bad token · 403 disabled account

    X-Installation-ID: <uuid>
        -> InstallationId       which app installation is calling (login only)

The CATALOG endpoints need no token at all: the catalog is public content,
the same for everyone (and that's what lets a CDN cache it).

ASYNC: every dependency here is `async def`. A plain `def` dependency would
be sent to the thread pool on every request, a hop we don't need.

Android analogy: Hilt. A route asks for `SettingsServiceDep` and FastAPI builds
the chain (database session -> current user -> service) for each request.
FastAPI caches a dependency WITHIN one request: get_current_user and the
service share the same database session.
"""

import uuid
from typing import Annotated

from fastapi import Depends, Header, Request
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import ForbiddenError, UnauthorizedError
from app.core.rate_limit import RateLimiter, geo_limit
from app.core.security import InvalidTokenError, decode_access_token
from app.models import User, UserRole
from app.repositories import UserRepository
from app.services import (
    AuthService,
    CatalogAdminService,
    ModerationService,
    CatalogService,
    DeviceService,
    GeoService,
    MeService,
    SearchService,
    SettingsService,
    PackService,
    PlanningService,
    SharingService,
    SyncPullService,
    SyncPushService,
    TripService,
)
from app.services.auth_service import refuse_disabled

# "An AsyncSession, created by get_db()".
DbSession = Annotated[AsyncSession, Depends(get_db)]

# Reads "Authorization: Bearer <token>". tokenUrl adds Swagger's "Authorize"
# button. auto_error=False: we raise OUR 401 (the one error shape).
oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{settings.api_v1_prefix}/auth/login", auto_error=False)

INVALID_TOKEN_MESSAGE = "Invalid or expired token. Please log in again."


async def get_current_user(
    db: DbSession,
    token: Annotated[str | None, Depends(oauth2_scheme)],
) -> User:
    """The bearer token -> the logged-in User (loaded fresh on every request)."""
    if token is None:
        raise UnauthorizedError("Not authenticated. Log in and send 'Authorization: Bearer <token>'.")

    try:
        user_id = decode_access_token(token)  # microseconds of CPU: fine on the loop
    except InvalidTokenError:
        raise UnauthorizedError(INVALID_TOKEN_MESSAGE)

    user = await UserRepository(db).get_by_id(user_id)
    if user is None:
        raise UnauthorizedError(INVALID_TOKEN_MESSAGE)
    refuse_disabled(user)
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


# ROLES: TRAVELLER < EDITOR < ADMIN. Each role can do everything the ones
# before it can. Checked on the server for every request: hiding a button in
# an admin screen is not security. (Used from Phase 6.)
ROLE_RANK = {UserRole.TRAVELLER: 0, UserRole.EDITOR: 1, UserRole.ADMIN: 2}


def require_role(minimum: UserRole):
    """A dependency factory: Depends(require_role(UserRole.EDITOR)) -> 403 for travellers."""

    async def check(user: CurrentUser) -> User:
        if ROLE_RANK[user.role] < ROLE_RANK[minimum]:
            raise ForbiddenError(f"This needs the {minimum.value} role.")
        return user

    return check


async def get_installation_id(
    x_installation_id: Annotated[
        uuid.UUID | None,
        Header(
            alias="X-Installation-ID",
            description="The app installation's id (a UUID the app generates once and keeps). "
            "Sent at login so logging out can stop this device's notifications.",
        ),
    ] = None,
) -> uuid.UUID | None:
    """Missing = an unknown client (Swagger, curl): the session isn't tied to a device."""
    return x_installation_id


InstallationId = Annotated[uuid.UUID | None, Depends(get_installation_id)]


# ------------------------------------------------------------------ services


async def get_auth_service(db: DbSession) -> AuthService:
    return AuthService(db)


async def get_me_service(db: DbSession, user: CurrentUser) -> MeService:
    return MeService(db, user)


async def get_settings_service(db: DbSession, user: CurrentUser) -> SettingsService:
    return SettingsService(db, user)


async def get_device_service(db: DbSession, user: CurrentUser) -> DeviceService:
    return DeviceService(db, user)


async def get_catalog_service(db: DbSession) -> CatalogService:
    """No CurrentUser: the catalog is public."""
    return CatalogService(db)


async def get_geo_service(db: DbSession) -> GeoService:
    return GeoService(db)


async def get_search_service(db: DbSession) -> SearchService:
    return SearchService(db)


async def get_trip_service(db: DbSession, user: CurrentUser) -> TripService:
    return TripService(db, user)


async def get_sync_push_service(db: DbSession, user: CurrentUser) -> SyncPushService:
    return SyncPushService(db, user)


async def get_sync_pull_service(db: DbSession, user: CurrentUser) -> SyncPullService:
    return SyncPullService(db, user)


async def get_sharing_service(db: DbSession, user: CurrentUser) -> SharingService:
    return SharingService(db, user)


async def get_catalog_admin_service(db: DbSession, user: CurrentUser) -> CatalogAdminService:
    return CatalogAdminService(db, user)


async def get_moderation_service(db: DbSession, user: CurrentUser) -> ModerationService:
    return ModerationService(db, user)


async def get_pack_service(db: DbSession) -> PackService:
    return PackService(db)


async def get_planning_service(db: DbSession, user: CurrentUser) -> PlanningService:
    return PlanningService(db, user)


async def geo_rate_limit(request: Request, db: DbSession) -> None:
    """
    Phase 2: nearby, locate and search share one budget per IP address
    (app/core/rate_limit.py). A router-level dependency, so no route can
    forget it. It COMMITS the count before the route runs.
    """
    client_ip = "unknown"
    if request.client is not None:
        client_ip = request.client.host
    await RateLimiter(db).hit(geo_limit(), client_ip)


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]
MeServiceDep = Annotated[MeService, Depends(get_me_service)]
SettingsServiceDep = Annotated[SettingsService, Depends(get_settings_service)]
DeviceServiceDep = Annotated[DeviceService, Depends(get_device_service)]
CatalogServiceDep = Annotated[CatalogService, Depends(get_catalog_service)]
GeoServiceDep = Annotated[GeoService, Depends(get_geo_service)]
SearchServiceDep = Annotated[SearchService, Depends(get_search_service)]
TripServiceDep = Annotated[TripService, Depends(get_trip_service)]
SyncPushServiceDep = Annotated[SyncPushService, Depends(get_sync_push_service)]
SyncPullServiceDep = Annotated[SyncPullService, Depends(get_sync_pull_service)]
SharingServiceDep = Annotated[SharingService, Depends(get_sharing_service)]
PlanningServiceDep = Annotated[PlanningService, Depends(get_planning_service)]
PackServiceDep = Annotated[PackService, Depends(get_pack_service)]
CatalogAdminServiceDep = Annotated[CatalogAdminService, Depends(get_catalog_admin_service)]
ModerationServiceDep = Annotated[ModerationService, Depends(get_moderation_service)]
