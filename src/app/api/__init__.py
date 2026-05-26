"""HTTP API package — composition of the routers under ``app.api.*``.

Role
----
Single place that knows which routers exist and how they're mounted. Adding
a new resource means: add a router module, import it here, include it.

The ``build_api_router`` indirection (rather than mounting routers in
``main.py``) keeps ``main.py`` short and lets us swap the prefix scheme
("/v1") in one place if we ever version the API.
"""

from fastapi import APIRouter

from . import auth, events, health, items

__all__ = ["build_api_router"]


def build_api_router() -> APIRouter:
    """Compose all sub-routers into one. ``main.py`` mounts this at "/".

    Tags here drive OpenAPI grouping. Prefixes here become the URL paths.
    """
    router = APIRouter()
    router.include_router(health.router, tags=["health"])
    router.include_router(auth.router, prefix="/auth", tags=["auth"])
    router.include_router(items.router, prefix="/items", tags=["items"])
    router.include_router(events.router, prefix="/events", tags=["events"])
    return router
