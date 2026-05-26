"""Postgres LISTEN/NOTIFY broker — the live tail for SSE.

Role
----
This module owns the single long-lived asyncpg connection that holds
``LISTEN event_log`` for the lifetime of the process, and fans incoming
notifications out to per-subscriber asyncio queues. Subscribers are
attached by ``app/api/events.py`` (the SSE endpoint); the publisher side
is the ``pg_notify(...)`` call inside the ``@versioned`` listener
(``app/data/meta/versioned.py``).

Why not the SQLAlchemy pool
---------------------------
SQLAlchemy's async pool checks connections in and out per query. LISTEN
binds a *session*-scoped subscription to a *physical* connection — checking
it back into the pool drops the subscription, and the next checkout opens
a different physical connection. So this broker opens its own asyncpg
connection directly from ``settings.database_url`` (stripping the
``+asyncpg`` SQLAlchemy dialect suffix) and keeps it pinned for the
lifetime of the process.

Why one connection per process and not per subscriber
-----------------------------------------------------
LISTEN connections are expensive (one TCP socket + one Postgres backend
each) and the channel is single-tenant — every subscriber wants the same
firehose, then filters in Python. So we run a single LISTEN and fan out
to in-process ``asyncio.Queue`` instances, one per HTTP subscriber.

Decisions / tradeoffs
---------------------
* **Lifecycle**: ``EventBroker.start()`` and ``stop()`` are idempotent and
  driven from the FastAPI ``_lifespan`` in ``app/main.py``. A failed start
  (e.g., DB unreachable at boot) propagates — we don't silently downgrade
  to no-events; the operator should see it.
* **Subscriber queues are bounded** (``maxsize=256``). On overflow we drop
  the *oldest* item and log a warning. SSE has its own resumption protocol
  (Last-Event-ID); a client that falls behind enough to overflow can
  reconnect and replay from the audit log. We never block the LISTEN task.
* **Payload is a UUID string only**. The pg_notify payload is the
  ``event_log.event_id`` of the new row — small (~36 bytes), well under
  Postgres' 8000-byte NOTIFY limit, and forces subscribers to reload the
  row from the DB (which is also where the visibility filter runs against
  current state, not at-publish state).
* **No reconnect loop**. asyncpg raises on disconnect; in production you
  want to know. If you need at-least-once delivery semantics over a flaky
  network, that's a different feature: combine LISTEN/NOTIFY with the
  audit log's Last-Event-ID replay (which already exists for free) on
  every reconnect.

When modifying
--------------
* If you add a second channel, take a ``channel: str`` parameter on
  ``subscribe`` and route notifications by channel name. Don't add a
  second module-level broker — keep one connection per process.
* Don't reach into ``_subscribers`` from outside this module. Subscribe
  through :func:`EventBroker.subscribe` so the cleanup is guaranteed.
* The broker is a singleton via :func:`get_broker`. Tests that need a
  fresh broker should call :func:`reset_broker_for_tests`.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import asyncpg

from app.config import get_settings
from app.logging import get_logger

__all__ = [
    "EventBroker",
    "get_broker",
    "reset_broker_for_tests",
]

_CHANNEL = "event_log"
_QUEUE_MAXSIZE = 256

_log = get_logger(__name__)


def _asyncpg_dsn(sqlalchemy_url: str) -> str:
    """Convert ``postgresql+asyncpg://...`` (SQLAlchemy form) into the plain
    ``postgresql://...`` DSN asyncpg's ``connect()`` expects."""
    return sqlalchemy_url.replace("postgresql+asyncpg://", "postgresql://", 1)


class EventBroker:
    """One LISTEN connection per process, fanning out to per-subscriber queues."""

    def __init__(self) -> None:
        self._conn: asyncpg.Connection | None = None
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._start_lock = asyncio.Lock()
        self._started = False

    async def start(self) -> None:
        """Open the LISTEN connection. Idempotent."""
        async with self._start_lock:
            if self._started:
                return
            dsn = _asyncpg_dsn(str(get_settings().database_url))
            conn = await asyncpg.connect(dsn)
            await conn.add_listener(_CHANNEL, self._on_notify)
            self._conn = conn
            self._started = True
            _log.info("event_broker_started", channel=_CHANNEL)

    async def stop(self) -> None:
        """Close the LISTEN connection and drain subscribers. Idempotent."""
        async with self._start_lock:
            if not self._started:
                return
            conn = self._conn
            self._conn = None
            self._started = False
            # Detach all subscribers — the queues are still referenced by
            # the SSE generators, but those will exit on the next iteration
            # when their cancellation lands. We don't push a sentinel; the
            # generators' own cancellation handling takes care of teardown.
            self._subscribers.clear()
            if conn is not None:
                try:
                    await conn.remove_listener(_CHANNEL, self._on_notify)
                finally:
                    await conn.close()
            _log.info("event_broker_stopped", channel=_CHANNEL)

    def _on_notify(
        self,
        _connection: object,
        _pid: int,
        _channel: str,
        payload: str,
    ) -> None:
        """asyncpg listener callback. Sync — runs in asyncpg's protocol task.

        We do the minimum here: hand the payload (event_id string) to every
        subscriber's queue. If a queue is full we drop the oldest, log it,
        and move on. The listener must never block the asyncpg loop.
        """
        for queue in self._subscribers:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                _log.warning(
                    "event_broker_queue_overflow",
                    channel=_CHANNEL,
                    maxsize=_QUEUE_MAXSIZE,
                )
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                # Race: another notify between the full-check and the put.
                # Drop this event — the subscriber can resync via Last-Event-ID.
                _log.warning("event_broker_queue_full_race", channel=_CHANNEL)

    @asynccontextmanager
    async def subscribe(self) -> AsyncGenerator[asyncio.Queue[str], None]:
        """Register a subscriber queue for the duration of the context.

        Usage::

            async with broker.subscribe() as queue:
                while True:
                    event_id = await queue.get()
                    ...

        The queue is bounded; on overflow the oldest entry is dropped (see
        ``_on_notify``). Cleanup on exit is guaranteed even if the consumer
        raises or is cancelled.
        """
        if not self._started:
            raise RuntimeError(
                "EventBroker.subscribe called before start(). The broker's "
                "lifecycle is owned by app.main._lifespan."
            )
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=_QUEUE_MAXSIZE)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)


_broker: EventBroker | None = None


def get_broker() -> EventBroker:
    """Process-wide singleton accessor. Lazily constructed; lifecycle is
    driven by :func:`app.main.create_app`'s lifespan."""
    global _broker
    if _broker is None:
        _broker = EventBroker()
    return _broker


def reset_broker_for_tests() -> None:
    """Wipe the module-level broker so the next ``get_broker()`` call
    constructs a fresh one. Tests use this when they need to rebind the
    broker to a per-test DSN or restart it between fixtures."""
    global _broker
    _broker = None
