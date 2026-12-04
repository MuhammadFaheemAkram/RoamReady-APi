"""
Collects all versioned routers. main.py mounts this under /api/v1.
New feature later? Add its router file and one include_router line here.
"""

from fastapi import APIRouter

from app.api.openapi_errors import errors
from app.api.routes import admin_catalog, admin_ingestion, auth, catalog, geo, me, packs, planning, search, settings, sharing, sync, trips

api_router = APIRouter()

# The errors each group of routes can return, documented in /openapi.json
# (app/api/openapi_errors.py). Route-specific ones (409, 429) are declared
# on the routes themselves.
#   400 a body that isn't JSON     401 no / bad token     403 disabled account
#   404 an id in the path          422 invalid input or a business rule
PUBLIC = errors(404, 422)
TRAVELLER = errors(400, 401, 403, 404, 422)

api_router.include_router(auth.router, responses=errors(400, 422))
api_router.include_router(me.router, responses=TRAVELLER)
api_router.include_router(settings.router, responses=TRAVELLER)
api_router.include_router(trips.router, responses=TRAVELLER)
api_router.include_router(sync.router, responses=TRAVELLER)
api_router.include_router(sharing.router, responses=TRAVELLER)
api_router.include_router(planning.router, responses=TRAVELLER)
# geo BEFORE catalog: /cities/locate must not be read as /cities/{city_id}
# with city_id = "locate" (app/api/routes/geo.py).
api_router.include_router(geo.router, responses=PUBLIC)
api_router.include_router(search.router, responses=PUBLIC)
api_router.include_router(catalog.router, responses=PUBLIC)
api_router.include_router(packs.router, responses=PUBLIC)
# Phase 6: catalog editing, for EDITOR and ADMIN accounts.
api_router.include_router(admin_catalog.router, responses=TRAVELLER)
api_router.include_router(admin_ingestion.router, responses=TRAVELLER)
