"""``/events`` SSE endpoint — authenticated, resumable live event stream.

Role
----
The HTTP adapter for ``app/services/events.py``. One route: ``GET /events``.
It streams ``event_log`` rows to the authenticated client as Server-Sent
Events. The audit log + UUIDv7 ids + Postgres LISTEN/NOTIFY all compose
into a properly-built SSE endpoint that handles the things half-built
SSE tutorials skip:

* **Resumption**: clients reconnect with ``Last-Event-ID`` (header) or
  ``?last_event_id=`` (query); we replay missed events from the audit
  log, then attach to the live tail.
* **No replay race**: we subscribe to the broker *before* querying the
  audit log, so events that arrive during the replay query are buffered
  and delivered after the replay, deduped by id.
* **Heartbeats**: ``EventSourceResponse(ping=15)`` writes ``: ping``
  comment lines every 15 seconds to keep proxies and load-balancers from
  closing idle connections.
* **Proxy buffering**: ``X-Accel-Buffering: no`` tells nginx not to
  buffer the response. Cache-Control / content-type are set by
  ``EventSourceResponse``.

Why bespoke auth instead of CurrentUserDep
------------------------------------------
``CurrentUserDep`` (in ``app/deps.py``) injects an ``AsyncSession`` and
that session lives until FastAPI runs the dep's cleanup — which, for a
streaming response, is *after the stream ends*. With long-lived SSE
streams that pins one pool connection per subscriber, exhausting the
pool. We instead resolve the user inside this module, with a session
that closes before the generator starts. The generator itself opens
fresh short-lived sessions per query (replay batch, per-event visibility
check). One auth round-trip, no held connection.

Two scopes, one endpoint
------------------------
* ``?scope=mine`` (default): events I caused — ``actor_id == me``.
* ``?scope=owned``: events on resources I own — driven by the
  ownership-predicate registry in ``app/services/events.py``.

When modifying
--------------
* Resumption: ``Last-Event-ID`` header is the W3C SSE spec for browser
  ``EventSource``; ``?last_event_id=`` is for non-browser clients (curl,
  language SDKs) that find header round-trips inconvenient. Both must
  remain supported; the explicit query param wins when both are set.
* If you add fields to ``EventOut``, no change is needed here — we
  serialize via ``model_dump(mode="json")``.
* Don't add business logic. New filters / scopes go in
  ``app/services/events.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Header, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select
from sse_starlette.sse import EventSourceResponse

from app.data.database import session_scope
from app.data.model import EventLog, User
from app.data.pubsub import get_broker
from app.deps import SettingsDep
from app.errors import AuthenticationError
from app.logging import actor_id_var, get_logger
from app.security.jwt import decode_token
from app.services.events import (
    EventOut,
    Scope,
    event_visible_to,
    replay_events,
)

router = APIRouter()

_log = get_logger(__name__)


async def _resolve_user(session: AsyncSession, *, token: str, jwt_secret: str) -> User:
    """Decode the bearer token and load the User.

    Same contract as ``app.deps.get_current_user``, minus the
    ``set_change_context`` call (SSE doesn't write). Inlined here because
    the SSE route needs to close its auth session before the response
    starts streaming — see module docstring.
    """
    try:
        claims = decode_token(token, secret=jwt_secret, expected_type="access")
    except ValueError as e:
        raise AuthenticationError(str(e)) from e

    try:
        user_id = UUID(claims["sub"])
    except (KeyError, ValueError) as e:
        raise AuthenticationError("Malformed token subject.") from e

    user = (
        await session.execute(select(User).where(User.entity_id == user_id))
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        raise AuthenticationError("User no longer valid.")
    return user


def _to_sse_message(event: EventOut) -> dict[str, Any]:
    """Translate one ``EventOut`` into sse-starlette's message dict shape.

    ``id`` is set to the ``event_id`` so the client's next reconnect sends
    it as ``Last-Event-ID``. ``event`` is the lowercased operation
    (``insert`` / ``update`` / ``delete``), making client-side
    ``addEventListener("insert", ...)`` natural.
    """
    return {
        "id": str(event.event_id),
        "event": event.operation.lower(),
        "data": event.model_dump_json(),
    }


@router.get("", operation_id="events_stream")
async def stream_events_endpoint(
    settings: SettingsDep,
    scope: Annotated[Scope, Query()] = "mine",
    last_event_id: Annotated[UUID | None, Query()] = None,
    authorization: Annotated[str | None, Header()] = None,
    last_event_id_header: Annotated[str | None, Header(alias="last-event-id")] = None,
) -> EventSourceResponse:
    """Stream events as Server-Sent Events.

    Auth: ``Authorization: Bearer <jwt>``. 401 on missing/invalid.

    Resumption: send ``Last-Event-ID: <uuid>`` (browser EventSource sets
    this automatically on reconnect) or ``?last_event_id=<uuid>``. Both
    forms accepted; the query param wins if both are set.
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise AuthenticationError("Missing bearer token.")
    token = authorization.split(" ", 1)[1].strip()
    jwt_secret = settings.jwt_secret.get_secret_value()

    # Resolve auth in a *closed-before-stream-starts* session. See module
    # docstring for the rationale (no held pool connection per subscriber).
    async with session_scope() as auth_session:
        user = await _resolve_user(auth_session, token=token, jwt_secret=jwt_secret)
    actor_id_var.set(str(user.entity_id))

    # Explicit query param beats header. Both can omit; then it's a fresh
    # connection with no replay.
    effective_last_id: UUID | None = last_event_id
    if effective_last_id is None and last_event_id_header:
        try:
            effective_last_id = UUID(last_event_id_header)
        except ValueError:
            # Spec says the client may pass arbitrary strings; we ignore
            # ones that aren't UUIDs rather than 400ing.
            effective_last_id = None

    broker = get_broker()
    owner_id = user.entity_id

    async def _generator() -> AsyncIterator[dict[str, Any]]:
        # The sequencing here is load-bearing — read carefully.
        #
        # 1. ``broker.subscribe()`` registers our queue BEFORE the replay
        #    query runs. Any NOTIFY that fires during the query lands in
        #    our queue and is delivered after the replay.
        # 2. The replay query returns the batch of missed events newer
        #    than ``Last-Event-ID``. We yield them and track the highest
        #    event_id we replayed.
        # 3. Live tail: each live notification carries an event_id. If
        #    that id is ``<= max_replayed_id`` we drop it (it was already
        #    delivered via the replay batch). Otherwise we reload the row
        #    and apply the per-row visibility filter.
        #
        # Why per-row reload: the NOTIFY payload is just the id, on
        #    purpose — we want the visibility check to run against
        #    current state, not at-publish state. With LISTEN/NOTIFY rates
        #    the extra single-row SELECT is cheap.
        async with broker.subscribe() as queue:
            # --- replay phase ---
            try:
                async with session_scope() as session:
                    replay = await replay_events(
                        session,
                        owner_id=owner_id,
                        scope=scope,
                        last_event_id=effective_last_id,
                    )
            except Exception:
                _log.exception("sse_replay_failed", scope=scope)
                raise

            max_replayed_id: UUID | None = effective_last_id
            for ev in replay:
                yield _to_sse_message(ev)
                max_replayed_id = ev.event_id

            # --- live tail phase ---
            while True:
                try:
                    payload = await queue.get()
                except asyncio.CancelledError:
                    # Client disconnected or shutdown. broker.subscribe()
                    # finally-block unregisters the queue.
                    raise
                try:
                    event_id_uuid = UUID(payload)
                except ValueError:
                    _log.warning("sse_bad_notify_payload", payload=payload)
                    continue
                if max_replayed_id is not None and event_id_uuid <= max_replayed_id:
                    continue

                async with session_scope() as session:
                    row = await session.get(EventLog, event_id_uuid)
                    if row is None:
                        # NOTIFY fires at COMMIT, so this shouldn't happen
                        # — but if a future test or admin tool deletes
                        # an event_log row, skip rather than crash.
                        continue
                    event = EventOut.model_validate(row)
                    visible = await event_visible_to(
                        session, event, owner_id=owner_id, scope=scope
                    )
                if not visible:
                    continue
                yield _to_sse_message(event)

    return EventSourceResponse(
        _generator(),
        ping=15,
        headers={"X-Accel-Buffering": "no"},
    )
