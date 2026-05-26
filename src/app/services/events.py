"""Event-log read service — the source of replay + live-stream filtering for SSE.

Role
----
Two things only:

1. ``replay_events`` — the SQL query that returns ``event_log`` rows
   newer than a given ``Last-Event-ID``, filtered by the requested
   ``scope``. This is what the SSE endpoint calls on connect.
2. ``event_visible_to`` — the predicate the SSE endpoint applies to each
   *live* notification (re-fetched by id) before yielding it. Same filter
   semantics as the replay query, but per-row instead of per-batch.

Both functions are pure of transport. The router in ``app/api/events.py``
is the only caller.

Scope semantics
---------------
* ``scope="mine"``:  events the user *caused* (``actor_id == user``). Cheap;
  one column compare. The natural default — it's "show me my activity."
* ``scope="owned"``: events on rows the user *owns* (e.g., an ``item``
  with ``owner_id == user``). Requires joining each event to its source
  table to evaluate ownership. The registry below maps each ``entity_type``
  to a SQL EXISTS predicate. New ``@versioned`` resources opt in by
  registering their ownership predicate here.

Decisions / tradeoffs
---------------------
* The ownership-predicate registry lives in this file (and not, e.g.,
  on the model class) because it's a query concern, not a model concern.
  Models stay framework-free.
* ``stream_events`` orders by ``event_id ASC`` because UUIDv7 is
  time-sortable — there's no need to sort by ``recorded_at``, and ordering
  by the PK is cheap. This is also what makes ``Last-Event-ID`` work as a
  cursor: "give me everything after this id" is a single index-range scan.
* ``event_visible_to`` for ``scope=owned`` issues one ``EXISTS`` query per
  live notification. With LISTEN/NOTIFY rates (humans editing items) that's
  fine. If you ever push this to high-throughput machine writes, the right
  fix is a per-subscriber ownership cache (``set[UUID]``) populated on
  connect and updated when ``entity_type=item`` events with relevant
  ownership shifts arrive. Don't optimise prematurely.

When modifying
--------------
* Adding a ``@versioned`` resource: register it in
  :data:`OWNERSHIP_PREDICATES` so ``scope=owned`` returns its events.
  Without an entry, those events are simply invisible under that scope —
  no error, just zero rows.
* If you change the ``EventOut`` shape, update ``app/api/events.py``
  (it serializes ``model_dump(mode="json")`` straight to SSE ``data:``).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import ColumnElement, exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import or_

from app.data.model import EventLog, Item

__all__ = [
    "EventOut",
    "OWNERSHIP_PREDICATES",
    "Scope",
    "event_visible_to",
    "replay_events",
]


Scope = Literal["mine", "owned"]


class EventOut(BaseModel):
    """Serializable shape of one ``event_log`` row.

    What goes on the SSE ``data:`` line. Includes everything a subscriber
    needs to react: the ``entity_type``/``entity_id`` to identify the
    resource, the ``operation`` to know whether to refetch / remove from
    cache / etc., and ``actor_id`` + ``correlation_id`` for downstream
    correlation. No ``version_id`` — clients should reload the resource by
    ``entity_id``, not by version.
    """

    model_config = ConfigDict(from_attributes=True)

    event_id: UUID
    entity_type: str
    entity_id: UUID
    operation: str
    actor_id: UUID | None
    correlation_id: UUID | None
    recorded_at: datetime


# Registry: entity_type → SQL predicate that asserts "this row belongs to ``owner_id``."
# The predicate is applied as ``WHERE EXISTS(...)`` so it produces no extra
# rows even when the same event_log row matches multiple entity types
# (impossible today, but the shape is right for the future).
#
# To add a new @versioned resource here: register a lambda that takes
# the owner UUID and returns a SQL predicate joining EventLog to the
# resource's table via entity_id.
OWNERSHIP_PREDICATES: dict[str, Callable[[UUID], ColumnElement[bool]]] = {
    "item": lambda owner_id: exists(
        select(Item.entity_id)
        .where(Item.entity_id == EventLog.entity_id)
        .where(Item.owner_id == owner_id)
        .correlate(EventLog.__table__)
    ),
}


def _scope_filter(*, owner_id: UUID, scope: Scope) -> ColumnElement[bool]:
    """Build the SQL filter expression for the given scope.

    ``mine``  → ``event_log.actor_id = :owner_id``
    ``owned`` → ``OR`` of every registered ownership predicate, scoped to
                its ``entity_type``. With one resource (Item) registered,
                that's ``entity_type = 'item' AND EXISTS(...)``.
    """
    if scope == "mine":
        return EventLog.actor_id == owner_id  # type: ignore[return-value]
    # scope == "owned"
    clauses: list[ColumnElement[bool]] = []
    for entity_type, predicate_fn in OWNERSHIP_PREDICATES.items():
        clauses.append(
            (EventLog.entity_type == entity_type) & predicate_fn(owner_id)  # type: ignore[operator]
        )
    if not clauses:
        # No resources registered — nothing is ever visible. Encode this as
        # a literal-false predicate so the query is still valid SQL.
        return EventLog.event_id != EventLog.event_id  # type: ignore[return-value]
    return or_(*clauses)


async def replay_events(
    session: AsyncSession,
    *,
    owner_id: UUID,
    scope: Scope,
    last_event_id: UUID | None,
    limit: int = 500,
) -> list[EventOut]:
    """Return events newer than ``last_event_id`` that match ``scope``.

    Ordered by ``event_id`` ASC (UUIDv7 time-sortable). ``limit`` caps the
    replay batch; if there are more matching events the subscriber will
    receive them via the live tail (the broker has already started
    buffering by the time this query runs — see the router).
    """
    stmt = (
        select(EventLog)
        .where(_scope_filter(owner_id=owner_id, scope=scope))
        .order_by(EventLog.event_id)  # type: ignore[arg-type]
        .limit(limit)
    )
    if last_event_id is not None:
        stmt = stmt.where(EventLog.event_id > last_event_id)  # type: ignore[arg-type]

    rows = (await session.execute(stmt)).scalars().all()
    return [EventOut.model_validate(r) for r in rows]


async def event_visible_to(
    session: AsyncSession,
    event: EventOut,
    *,
    owner_id: UUID,
    scope: Scope,
) -> bool:
    """Return whether ``event`` should be delivered to a subscriber with
    the given ``owner_id`` and ``scope``.

    For ``scope=mine`` this is a UUID compare. For ``scope=owned`` it's a
    single-row ``EXISTS`` against the registered ownership predicate for
    the event's ``entity_type``. Unregistered entity types are invisible
    under ``owned`` — same semantics as the replay query.
    """
    if scope == "mine":
        return event.actor_id == owner_id
    predicate_fn = OWNERSHIP_PREDICATES.get(event.entity_type)
    if predicate_fn is None:
        return False
    # Re-evaluate the registered predicate against this specific event_log
    # row: pin event_id, AND the correlated ownership EXISTS. One row back
    # = visible; zero rows = not visible.
    stmt = select(EventLog.event_id).where(  # type: ignore[arg-type]
        EventLog.event_id == event.event_id,
        predicate_fn(owner_id),
    )
    result = await session.execute(stmt)
    return result.first() is not None
