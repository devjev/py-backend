"""FastAPI application factory + module-level ``app`` instance.

Role
----
Composition root for the HTTP entrypoint. Two deployment shapes share
this module:

* ``uvicorn app.main:app`` — HTTP server, exposes both the REST API and
  the MCP server (mounted at ``/mcp``).
* ``python -m app.mcp_server`` — stdio FastMCP only. Does *not* import
  this file; it reaches the same FastMCP instance via
  ``app/mcp/server.py``.

Both end up calling the same service layer.

Decisions / tradeoffs
---------------------
* The factory is a function, ``app`` is built at import time. uvicorn
  needs an importable target; the factory shape lets tests build their
  own app via ``create_app()`` with overrides.
* FastMCP's HTTP app is **mounted with its own lifespan chained into
  the FastAPI lifespan**. Without that, FastMCP's StreamableHTTP task
  group is never started and every tool call 500s with "task group not
  initialized." Don't reorder the lifespan stack lightly.
* ``mcp_server.http_app(path="/", ...)`` is mounted at ``/mcp``. The
  ``path="/"`` matters: without it, FastMCP would add its own ``/mcp``
  segment, yielding ``/mcp/mcp`` on the wire.
* Middleware order matters and is set explicitly: RequestID is added
  *last* so it ends up outermost (Starlette's add_middleware is LIFO).
  That guarantees the request_id is bound before AccessLog logs and is
  echoed even when CORS rejects a request.
* ``/docs`` and ``/openapi.json`` are exposed only when
  ``ENV != "prod"``. Production deployments don't want the schema doc
  publicly readable; if you do, expose it behind auth.
* ``redoc_url=None`` because we don't ship Redoc; ``/docs`` (Swagger UI)
  is the only doc endpoint.

When modifying
--------------
* Adding a new mount: do it after the routers, with any lifespan needs
  chained into ``_lifespan``.
* Adding middleware: remember LIFO — registration order is the reverse
  of execution order.
* Don't import models or services at module top level here that aren't
  needed for app construction. Heavy imports here slow ``uvicorn
  --reload`` cycles.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import build_api_router
from app.config import get_settings
from app.data.pubsub import get_broker
from app.errors import register_exception_handlers
from app.logging import configure_logging, get_logger
from app.mcp.server import build_mcp_server
from app.middleware import AccessLogMiddleware, RequestIDMiddleware

__all__ = ["app", "create_app"]


def create_app() -> FastAPI:
    """Build a fully-configured FastAPI app.

    Side effects: constructs the FastMCP server, chains its lifespan into
    the parent app's lifespan, registers middleware, routers, and
    exception handlers. Idempotent in the sense that calling twice
    produces independent app instances — tests rely on this.
    """
    settings = get_settings()

    # Build the MCP HTTP sub-app once so we can both chain its lifespan
    # and mount it. ``path="/"`` keeps the route at the mount root.
    mcp_server = build_mcp_server()
    mcp_app = mcp_server.http_app(path="/", transport="http")

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings)
        log = get_logger("app.lifespan")
        log.info("starting", env=settings.env)
        async with AsyncExitStack() as stack:
            # The MCP sub-app's lifespan starts its task group and
            # streamable-http manager. Skipping this is the #1 cause of
            # mysterious 500s on /mcp.
            await stack.enter_async_context(mcp_app.lifespan(app))
            # The SSE broker holds a dedicated asyncpg LISTEN connection
            # for the lifetime of the process. Started here so it's ready
            # before the first /events request lands; stopped on shutdown
            # via push_async_callback so it runs even on exception.
            broker = get_broker()
            await broker.start()
            stack.push_async_callback(broker.stop)
            try:
                yield
            finally:
                log.info("stopped")

    application = FastAPI(
        title="pg-py-backend",
        version="0.1.0",
        docs_url="/docs" if settings.env != "prod" else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.env != "prod" else None,
        lifespan=_lifespan,
    )

    # Middleware. Starlette runs them outermost-first; ``add_middleware``
    # is LIFO so the *last* add ends up *outermost*. We want:
    # RequestID (outermost) → AccessLog → CORS → routes.
    if settings.cors_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=[str(o) for o in settings.cors_origins],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    application.add_middleware(AccessLogMiddleware)
    application.add_middleware(RequestIDMiddleware)

    register_exception_handlers(application)
    application.include_router(build_api_router())
    application.mount("/mcp", mcp_app)

    return application


# Module-level singleton for ``uvicorn app.main:app``. Tests construct
# their own apps via ``create_app()`` plus ``app.dependency_overrides``.
app = create_app()
