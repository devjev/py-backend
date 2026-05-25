"""Structured logging via structlog, bridged from the stdlib root logger.

Role
----
Wires structlog so that:

* Application code uses ``get_logger(__name__).info("event", k=v)`` and
  gets structured records.
* Library logs (uvicorn, sqlalchemy) come through the same renderer via
  the stdlib bridge — no second log format on the wire.
* ``request_id`` and ``actor_id`` flow into every record automatically
  via contextvars, set once per request by middleware/auth.

Decisions / tradeoffs
---------------------
* structlog + stdlib bridge (not loguru, not pure structlog, not stdlib
  alone). The bridge means libraries that ``logging.getLogger(...)`` still
  produce JSON in prod. The cost is the extra ``ProcessorFormatter`` step;
  it's negligible.
* Two renderers: ``ConsoleRenderer(colors=True)`` in ``env=dev``, otherwise
  ``JSONRenderer``. Local dev wants human-readable; everything else wants
  one JSON object per line for log aggregators.
* ``request_id`` and ``actor_id`` are exposed as module-level contextvars
  rather than wrapped in a class. Other modules (middleware, deps, errors)
  import and set them directly; this is the cheapest way to thread a value
  through asyncio.
* ``cache_logger_on_first_use=True`` because we don't reconfigure logging
  mid-process and the caching is a measurable hot-path win.
* ``sqlalchemy.engine`` is forced to WARNING. ``echo=True`` is for
  debugging, never the default; even ``echo=False`` plus INFO can be noisy.

When modifying
--------------
* Don't add a new contextvar here without also setting it somewhere
  (middleware for inbound request data, auth dep for principal data).
  Empty contextvars produce nothing — they just look like dead code.
* If you add a processor to the chain, it must accept and return an
  ``EventDict`` (the structlog type, which is ``MutableMapping[str, Any]``).
  Returning ``dict[str, object]`` will work at runtime but pyright will
  fail under strict mode — see ``_bind_context_vars`` for the right
  signature.
"""

from __future__ import annotations

import logging
import sys
from contextvars import ContextVar

import structlog

from app.config import Settings

__all__ = ["configure_logging", "get_logger", "request_id_var", "actor_id_var"]

# Per-task request id, set by RequestIDMiddleware. Always populated for HTTP
# requests; None for MCP stdio calls and background tasks.
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

# Per-task actor id (string-form UUID), set by the auth dependency or by the
# MCP auth helper. None for unauthenticated paths (/healthz, /auth/login).
actor_id_var: ContextVar[str | None] = ContextVar("actor_id", default=None)


def _bind_context_vars(
    _logger: object, _method: str, event_dict: structlog.types.EventDict
) -> structlog.types.EventDict:
    """structlog processor: merge request_id / actor_id into every record.

    ``setdefault`` instead of plain assignment so an explicit value supplied
    by the caller (e.g., a background-job actor) wins over the contextvar.
    """
    rid = request_id_var.get()
    aid = actor_id_var.get()
    if rid is not None:
        event_dict.setdefault("request_id", rid)
    if aid is not None:
        event_dict.setdefault("actor_id", aid)
    return event_dict


def configure_logging(settings: Settings) -> None:
    """Wire structlog + stdlib logging. Idempotent in practice — re-running
    just rebinds the root logger's handler — but designed to be called
    exactly once from the FastAPI lifespan startup."""

    is_dev = settings.env == "dev"

    timestamper = structlog.processors.TimeStamper(fmt="iso", utc=True)
    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        _bind_context_vars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        timestamper,
    ]

    renderer: structlog.types.Processor = (
        structlog.dev.ConsoleRenderer(colors=True)
        if is_dev
        else structlog.processors.JSONRenderer()
    )

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderer,
        ],
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO if not is_dev else logging.DEBUG)

    # Library-specific quiets. ``sqlalchemy.engine`` at INFO logs every SQL
    # statement and parameter set; that's debugging, not operations.
    # ``uvicorn.access`` duplicates what ``AccessLogMiddleware`` already
    # writes in our preferred structured shape.
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Standard accessor. Use module name (``__name__``) as the bound logger
    name so log records show provenance."""
    return structlog.stdlib.get_logger(name)
