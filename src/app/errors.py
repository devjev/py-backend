"""Application error hierarchy and FastAPI exception handlers.

Role
----
Every error the application raises that should reach the client passes
through ``AppError``. The handler in :func:`register_exception_handlers`
renders these as ``application/problem+json`` per RFC 9457.

Why one hierarchy
-----------------
A single hierarchy means:

* HTTP responses share a stable shape — fields ``type``, ``title``,
  ``status``, ``detail``, ``code``, ``request_id``, plus arbitrary
  ``extras``. Clients can rely on it.
* MCP tool errors (``app/mcp/items.py``) raise the same exceptions; the
  FastMCP framework translates them into MCP errors at the tool boundary.
* Adding a new error type is one line — subclass ``AppError`` and set
  three class vars.

Decisions / tradeoffs
---------------------
* RFC 9457 (Problem Details) over ad-hoc JSON envelopes. The standard
  buys SDK generators, monitoring tooling, and consistent client UX.
* ``code`` is added on top of the standard fields. The RFC's ``type`` URL
  is symbolic ("about:blank/not_found"); ``code`` is the snake_case
  identifier clients can switch on.
* ``request_id`` is included in the body so logs and responses share
  one correlation handle. The header has it too, but bodies are easier
  to copy-paste into bug reports.
* ``RequestValidationError`` (FastAPI's pydantic validation failure)
  gets its own handler so the ``errors`` array surfaces in the response.
  Without that, clients only see a generic 422.
* 5xx errors log with ``log.exception(...)``; 4xx errors don't (they're
  client mistakes — logging at INFO via the access middleware is enough).

When modifying
--------------
* Adding a subclass: set ``status``, ``code``, ``default_title``. No
  handler change needed; the existing dispatcher catches ``AppError``.
* For ownership checks, raise ``NotFoundError`` rather than
  ``PermissionDeniedError`` for resources owned by other users. This
  avoids leaking existence information.
* If you need to map a third-party exception (e.g.,
  ``sqlalchemy.exc.IntegrityError``) to a Problem Details response, add
  a dedicated handler in :func:`register_exception_handlers` rather than
  catching it in every service.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.responses import JSONResponse

from app.logging import get_logger, request_id_var

__all__ = [
    "AppError",
    "NotFoundError",
    "PermissionDeniedError",
    "ValidationError",
    "ConflictError",
    "AuthenticationError",
    "register_exception_handlers",
]

_log = get_logger("app.errors")


class AppError(Exception):
    """Base class for all application errors translated to HTTP/MCP responses.

    Subclasses set ``status``, ``code``, and ``default_title`` as class
    vars. Instances can override ``detail`` (free-form message) and supply
    ``extras`` (dict merged into the response body — useful for things
    like a list of validation errors).
    """

    status: int = 500
    code: str = "internal_error"
    default_title: str = "Internal server error"

    def __init__(
        self,
        detail: str | None = None,
        *,
        extras: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail or self.default_title)
        self.detail: str = detail or self.default_title
        self.extras: dict[str, Any] = extras or {}


class NotFoundError(AppError):
    """404. Also used for "you don't own this resource" — see module docstring."""

    status = 404
    code = "not_found"
    default_title = "Resource not found"


class PermissionDeniedError(AppError):
    """403. Use when the actor *is* authenticated and *does* know the resource
    exists, but is not allowed to act on it (e.g., admin-only purge)."""

    status = 403
    code = "forbidden"
    default_title = "Permission denied"


class ValidationError(AppError):
    """422. For domain validation that pydantic can't enforce (e.g., a
    decoded cursor is malformed; a limit exceeds policy)."""

    status = 422
    code = "invalid_request"
    default_title = "Request failed validation"


class ConflictError(AppError):
    """409. Unique constraint or domain-level conflict (e.g., duplicate
    registration email)."""

    status = 409
    code = "conflict"
    default_title = "Conflict with existing resource"


class AuthenticationError(AppError):
    """401. Missing/expired/invalid bearer token, or unknown user."""

    status = 401
    code = "unauthenticated"
    default_title = "Authentication required"


def _problem(
    status: int, code: str, title: str, detail: str, extras: dict[str, Any]
) -> JSONResponse:
    """Build the Problem Details body. Single internal helper so every
    error path produces an identically-shaped response."""
    body: dict[str, Any] = {
        "type": f"about:blank/{code}",
        "title": title,
        "status": status,
        "detail": detail,
        "code": code,
    }
    rid = request_id_var.get()
    if rid:
        body["request_id"] = rid
    body.update(extras)
    return JSONResponse(status_code=status, content=body, media_type="application/problem+json")


def register_exception_handlers(app: FastAPI) -> None:
    """Wire AppError + RequestValidationError into FastAPI. Called once from
    :func:`app.main.create_app` after the routers are attached."""

    @app.exception_handler(AppError)
    async def _app_error(_req: Request, exc: AppError) -> JSONResponse:
        # Server errors (status >= 500) are real bugs — log with stack.
        # Client errors are normal traffic; the access log line is enough.
        if exc.status >= 500:
            _log.exception("unhandled app error", code=exc.code)
        return _problem(exc.status, exc.code, exc.default_title, exc.detail, exc.extras)

    @app.exception_handler(RequestValidationError)
    async def _validation(_req: Request, exc: RequestValidationError) -> JSONResponse:
        # Surface the pydantic error list so the client can actually fix
        # the request without reading a stacktrace.
        return _problem(
            422,
            "invalid_request",
            "Request failed validation",
            "One or more fields failed validation.",
            {"errors": exc.errors()},
        )
