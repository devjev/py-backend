"""``@versioned`` decorator — append-only audit trail for SQLModel entities.

Role
----
This is the audit machinery. Applying ``@versioned`` to a table-mapped class
gives you:

* A companion ``<tablename>_version`` table that holds every historical row
  state with ``valid_from`` / ``valid_until`` interval bookkeeping.
* A row in the global ``event_log`` table per mutation, indexed by
  ``entity_type``, ``entity_id``, ``actor_id``, and ``correlation_id``.

CLAUDE.md §4 rule #5 governs *when* to apply this: user-mutable data with a
history requirement, never identity/lookup/log tables.

Decisions / tradeoffs
---------------------
* Adapted from pg-webui-template's sibling decorator. Two intentional
  divergences:
  1. ``changed_by: str`` → ``actor_id: UUID``. We have real user ids; we use
     them.
  2. The companion table is built as a SQLAlchemy Core ``Table`` (not a
     SQLModel subclass). Source columns are mirrored verbatim via
     ``col.type``, so complex types (JSONB, ARRAY, custom enums) pass
     through with no Pydantic/SQLModel type re-mapping in the middle —
     which is the bug we hit first time round with the JSONB ``payload``.
* SQLAlchemy event listeners (``after_insert/update/delete``) are sync
  functions that take a sync ``connection`` argument. This is what the ORM
  passes; we use it directly. Works correctly under async sessions because
  the events fire inside the unit-of-work the async session drives.
* ``ChangeContext`` lives in a ``contextvars.ContextVar`` keyed per
  asyncio task. **Adapters** (FastAPI dep, MCP auth) set it once per
  request. **Services** never touch it. This is CLAUDE.md rule #7 —
  enforced by convention, not by the type system.
* Soft deletes are *not* DELETE operations. ``items_service.soft_delete_item``
  sets ``deleted_at`` and runs through ``after_update``, so the event_log
  shows UPDATE — not DELETE. DELETE in event_log means a true row removal
  (purge) and is rare by design.

When modifying
--------------
* The companion table is registered on ``SQLModel.metadata`` as a side
  effect of decoration. Importing the model is enough; you don't need to
  re-export the version class.
* If you add columns to a ``@versioned`` model, no migration is needed for
  the companion — the next ``metadata.create_all`` (or the next autogen
  migration) will pick them up because the companion is rebuilt from the
  source table's columns at class-definition time. Real migration tools
  may need an explicit autogen step for the companion; review.
* Don't access ``cls._version_table`` from application code. Query the
  ``<tablename>_version`` table by name through the session if you need
  history (see §10 in CLAUDE.md for example SQL).
* If you change ``ChangeContext`` fields, every adapter that calls
  ``set_change_context`` must be updated to match — and tests in
  ``test_audit.py`` should be extended to cover the new field.
"""

from __future__ import annotations

from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Boolean, Column, DateTime, Table, event, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlmodel import SQLModel

from app.data.ids import new_id

__all__ = [
    "ChangeContext",
    "clear_change_context",
    "get_change_context",
    "set_change_context",
    "versioned",
]


class ChangeContext:
    """Who is making this change, and which logical operation does it belong to.

    ``actor_id``       — UUID of the User making the change. ``None`` only for
                         pre-auth flows (e.g., self-registration) or system
                         jobs. Recorded onto every audited row.
    ``correlation_id`` — groups mutations that belong to one logical request.
                         Auto-generated if not provided; survives across
                         multiple ``@versioned`` saves within the same
                         change-context lifetime.

    ``__slots__`` is used because instances are short-lived per-request and
    we don't want a ``__dict__`` per change.
    """

    __slots__ = ("actor_id", "correlation_id")

    def __init__(
        self,
        actor_id: UUID | None = None,
        correlation_id: UUID | None = None,
    ) -> None:
        self.actor_id = actor_id
        self.correlation_id = correlation_id or new_id()


_change_context: ContextVar[ChangeContext | None] = ContextVar("_change_context", default=None)


def set_change_context(
    *,
    actor_id: UUID | None = None,
    correlation_id: UUID | None = None,
) -> ChangeContext:
    """Bind a ``ChangeContext`` to the current asyncio task.

    Adapters call this exactly once per request (or once per MCP tool
    invocation) after they've resolved the principal. Services never call
    it — that's CLAUDE.md rule #7.
    """
    ctx = ChangeContext(actor_id=actor_id, correlation_id=correlation_id)
    _change_context.set(ctx)
    return ctx


def get_change_context() -> ChangeContext | None:
    """Read the current change context. Called by the event listeners
    inside this module; you probably shouldn't need it from outside."""
    return _change_context.get()


def clear_change_context() -> None:
    """Explicitly drop the change context. Primarily for tests that want to
    simulate a system-actor write (``actor_id=None``)."""
    _change_context.set(None)


def versioned(cls: type[SQLModel]) -> type[SQLModel]:
    """Decorate a SQLModel table class to enable audit + companion version table.

    The companion table mirrors each column on the source table (with primary
    keys demoted to nullable indexed columns) and adds version bookkeeping
    columns. We build the companion as a plain SQLAlchemy Core ``Table`` so we
    inherit complex column types (JSONB, ARRAY, custom types) from the source
    verbatim, with no SQLModel/Pydantic type-mapping in the middle.
    """

    table_name: str = getattr(cls, "__tablename__", cls.__name__.lower())
    version_table_name = f"{table_name}_version"
    source_table: Table = cls.__table__  # type: ignore[attr-defined]

    mirrored_columns: list[Column[Any]] = []
    for col in source_table.columns:
        mirrored_columns.append(
            Column(
                col.name,
                col.type,
                nullable=True,
                index=(col.name == "entity_id"),
            )
        )

    version_table = Table(
        version_table_name,
        SQLModel.metadata,
        Column("version_id", PG_UUID(as_uuid=True), primary_key=True),
        *mirrored_columns,
        Column("valid_from", DateTime(timezone=True), nullable=False),
        Column("valid_until", DateTime(timezone=True), nullable=True),
        Column("version_deleted", Boolean, nullable=False, default=False),
        Column("correlation_id", PG_UUID(as_uuid=True), nullable=True, index=True),
        Column("actor_id", PG_UUID(as_uuid=True), nullable=True, index=True),
    )

    cls._version_table = version_table  # type: ignore[attr-defined]

    def _write_version_and_event(connection: Any, target: Any, operation: str) -> None:
        from app.data.model.event_log import EventLog

        ctx = get_change_context()
        version_id = new_id()
        correlation_id = ctx.correlation_id if ctx else new_id()
        actor_id = ctx.actor_id if ctx else None
        now = datetime.now(UTC)

        version_data: dict[str, Any] = {
            "version_id": version_id,
            "valid_from": now,
            "valid_until": None,
            "version_deleted": operation == "DELETE",
            "correlation_id": correlation_id,
            "actor_id": actor_id,
        }
        for col in source_table.columns:
            version_data[col.name] = getattr(target, col.name, None)

        connection.execute(version_table.insert().values(**version_data))

        event_log_table = EventLog.__table__
        event_log_id = new_id()
        connection.execute(
            event_log_table.insert().values(
                event_id=event_log_id,
                entity_type=table_name,
                entity_id=target.entity_id,
                version_id=version_id,
                operation=operation,
                correlation_id=correlation_id,
                actor_id=actor_id,
                recorded_at=now,
            )
        )

        # Announce the new event_log row to any SSE subscribers (see
        # app/data/pubsub.py). NOTIFY is delivered at COMMIT, so a rolled
        # back transaction never produces a phantom event. We pass the
        # event_id only — subscribers reload the full row to evaluate
        # their per-subscriber visibility filter.
        connection.execute(
            text("SELECT pg_notify('event_log', :payload)"),
            {"payload": str(event_log_id)},
        )

    def _close_previous_version(connection: Any, target: Any) -> None:
        connection.execute(
            version_table.update()
            .where(version_table.c.entity_id == target.entity_id)
            .where(version_table.c.valid_until.is_(None))
            .values(valid_until=datetime.now(UTC))
        )

    def after_insert(mapper: Any, connection: Any, target: Any) -> None:
        _write_version_and_event(connection, target, "INSERT")

    def after_update(mapper: Any, connection: Any, target: Any) -> None:
        _close_previous_version(connection, target)
        _write_version_and_event(connection, target, "UPDATE")

    def after_delete(mapper: Any, connection: Any, target: Any) -> None:
        _close_previous_version(connection, target)
        _write_version_and_event(connection, target, "DELETE")

    event.listen(cls, "after_insert", after_insert)
    event.listen(cls, "after_update", after_update)
    event.listen(cls, "after_delete", after_delete)

    return cls
