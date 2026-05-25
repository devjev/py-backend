"""HTTP middleware: request-id propagation + structured access logging.

Role
----
The two middlewares here ensure every HTTP request is observable:

1. ``RequestIDMiddleware`` mints (or honours) a request id, binds it to the
   contextvar that structlog reads, and echoes it on the response.
2. ``AccessLogMiddleware`` writes exactly one structured log line per
   response, with the method, path, status, and duration.

They run on the FastAPI app only — MCP tools have their own observability
path (FastMCP middleware would go in ``app/mcp/server.py`` if needed).

Decisions / tradeoffs
---------------------
* RequestID honours an inbound ``X-Request-ID`` if the client sends one;
  otherwise mints a UUIDv7. Honouring inbound ids lets upstream tracing
  (CDN, load balancer, browser tooling) correlate end-to-end.
* The request id is *always* echoed on the response, even on errors. This
  is what makes a 500 actionable — the client and server logs share an id.
* ``actor_id_var`` is set to ``None`` defensively inside RequestID and
  later overwritten by the auth dependency. The reset in ``finally`` is
  what cleans up between requests *and* what protects worker reuse under
  uvicorn — without it, a previous request's actor leaks into the
  ``configure_logging`` records of a subsequent unauthenticated request.
* Access log lives in middleware (not in a custom Uvicorn access logger)
  so it shares structlog's renderer and gets request_id + actor_id
  bindings for free.
* Errors don't get a try/except inside ``RequestIDMiddleware`` — the
  exception bubbles up to FastAPI's exception handlers
  (``errors.py:register_exception_handlers``) which know how to turn it
  into a Problem Details response.

When modifying
--------------
* Middleware order matters. Outer middlewares wrap inner ones. The
  intended order (defined in ``main.py``) is:
  RequestID → AccessLog → CORS → routes.
  RequestID outermost so the access log gets the id, and so the id is
  echoed even when CORS rejects a request.
* If you add a middleware here, register it in ``main.create_app`` and
  document the ordering implication.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.data.ids import new_id
from app.logging import actor_id_var, get_logger, request_id_var

__all__ = ["RequestIDMiddleware", "AccessLogMiddleware"]

_log = get_logger("app.access")


class RequestIDMiddleware(BaseHTTPMiddleware):
    """Mints or honours a request id; binds it to contextvars; echoes it on
    every response.

    Header name is lowercase ``x-request-id`` per HTTP/2 conventions; both
    ``Request`` and ``Response`` header dicts in Starlette are
    case-insensitive on read but write-as-given, so we set it lowercase on
    the response for consistency with the rest of the codebase.
    """

    HEADER = "x-request-id"

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        inbound = request.headers.get(self.HEADER)
        rid = inbound if inbound else str(new_id())
        token = request_id_var.set(rid)
        actor_token = actor_id_var.set(None)
        try:
            response = await call_next(request)
        finally:
            # Reset is what prevents a previous request's binding from
            # leaking into the next request under uvicorn worker reuse.
            request_id_var.reset(token)
            actor_id_var.reset(actor_token)
        response.headers[self.HEADER] = rid
        return response


class AccessLogMiddleware(BaseHTTPMiddleware):
    """One structured log line per response.

    Captures method, path, status, duration_ms. ``request_id`` and
    ``actor_id`` come in via the structlog ``_bind_context_vars`` processor,
    so they don't appear explicitly here.
    """

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        started = time.perf_counter()
        response: Response | None = None
        try:
            response = await call_next(request)
            return response
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            # If the request crashed before producing a response, we still
            # log a line with a 500-ish status so the request_id is
            # discoverable in the logs. The exception handler will produce
            # the real 5xx response separately.
            status = response.status_code if response is not None else 500
            _log.info(
                "http_request",
                method=request.method,
                path=request.url.path,
                status=status,
                duration_ms=duration_ms,
            )
