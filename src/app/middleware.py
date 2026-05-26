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

Why pure ASGI, not ``BaseHTTPMiddleware``
-----------------------------------------
Starlette's ``BaseHTTPMiddleware`` runs the inner app in a separate task
and pipes body chunks through an in-memory stream. That model breaks
``EventSourceResponse`` and other long-lived streaming responses:
intermittent "No response returned" errors when a prior SSE generator's
cancellation races with a subsequent request through the same middleware
chain. The fix, documented by Starlette maintainers in multiple issues,
is to write middleware as plain ASGI callables that wrap ``send`` rather
than as ``BaseHTTPMiddleware`` subclasses. We do that here.

Decisions / tradeoffs
---------------------
* RequestID honours an inbound ``X-Request-ID`` if the client sends one;
  otherwise mints a UUIDv7. Honouring inbound ids lets upstream tracing
  (CDN, load balancer, browser tooling) correlate end-to-end.
* The request id is *always* echoed on the response, even on errors. The
  echo happens via a ``send`` wrapper that injects the header into the
  ``http.response.start`` message — works for streaming and non-streaming
  responses alike.
* ``actor_id_var`` is set to ``None`` defensively inside RequestID and
  later overwritten by the auth dependency. The reset in ``finally`` is
  what cleans up between requests *and* what protects worker reuse under
  uvicorn — without it, a previous request's actor leaks into the
  ``configure_logging`` records of a subsequent unauthenticated request.
* Access log captures status from the ``http.response.start`` message.
  If no start message is sent (request crashes before producing a
  response), the default 500 is logged so the request_id is still
  discoverable.
* Errors are not caught in either middleware — exceptions bubble to
  FastAPI's exception handlers (``errors.py:register_exception_handlers``)
  which know how to turn them into Problem Details responses.

When modifying
--------------
* Middleware order matters. Outer middlewares wrap inner ones. The
  intended order (defined in ``main.py``) is:
  RequestID → AccessLog → CORS → routes.
  RequestID outermost so the access log gets the id, and so the id is
  echoed even when CORS rejects a request.
* If you add a middleware here, register it in ``main.create_app`` and
  document the ordering implication. Prefer pure ASGI over
  ``BaseHTTPMiddleware`` — see the section above.
"""

from __future__ import annotations

import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.data.ids import new_id
from app.logging import actor_id_var, get_logger, request_id_var

__all__ = ["RequestIDMiddleware", "AccessLogMiddleware"]

_log = get_logger("app.access")


class RequestIDMiddleware:
    """Mint/honour a request id, bind it to contextvars, echo on every response.

    Header name is lowercase ``x-request-id`` per HTTP/2 conventions. We
    inject the header into the ``http.response.start`` message rather than
    mutating a Response object — this works correctly even when the inner
    app is a streaming response.
    """

    HEADER = b"x-request-id"

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        # Read inbound X-Request-ID if present. Headers in the ASGI scope
        # are a list of (name_bytes, value_bytes); names are already
        # lowercased per ASGI spec.
        inbound: str | None = None
        for name, value in scope.get("headers", []):
            if name == self.HEADER:
                inbound = value.decode("latin-1")
                break

        rid = inbound if inbound else str(new_id())
        rid_bytes = rid.encode("latin-1")

        token = request_id_var.set(rid)
        actor_token = actor_id_var.set(None)

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((self.HEADER, rid_bytes))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_header)
        finally:
            # Reset is what prevents a previous request's binding from
            # leaking into the next request under uvicorn worker reuse.
            request_id_var.reset(token)
            actor_id_var.reset(actor_token)


class AccessLogMiddleware:
    """One structured log line per response.

    Captures method, path, status, duration_ms. ``request_id`` and
    ``actor_id`` come in via the structlog ``_bind_context_vars`` processor,
    so they don't appear explicitly here. The status is captured from the
    ``http.response.start`` message, which works for any response shape —
    JSON, streaming, SSE.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        # Mutable holder so the wrapped ``send`` can write status from
        # inside the closure. Default 500 — if the inner app crashes
        # before sending ``http.response.start``, the log line still has
        # a discoverable status.
        status_holder: dict[str, int] = {"status": 500}

        async def send_with_capture(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = int(message.get("status", 500))
            await send(message)

        try:
            await self.app(scope, receive, send_with_capture)
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            _log.info(
                "http_request",
                method=scope.get("method"),
                path=scope.get("path"),
                status=status_holder["status"],
                duration_ms=duration_ms,
            )
