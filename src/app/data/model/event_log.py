"""Global cross-entity audit index.

Role
----
The flat, chronological "what happened" table. One row per mutation of any
``@versioned`` entity. The full historical state lives in the per-entity
``<table>_version`` companion (e.g., ``item_version``); this table is the
fast cross-entity index you actually query for "who did what when" answers.

Decisions / tradeoffs
---------------------
* **Not @versioned.** This table *is* the audit trail; auditing the audit
  would never bottom out. It's append-only by usage — services and the
  decorator only ever INSERT, never UPDATE or DELETE.
* Foreign-key-free (CLAUDE.md §4 rule #3). ``entity_id``, ``version_id``,
  ``actor_id``, ``correlation_id`` all reference other tables by id
  without DB-side constraints. The audit decorator is the only writer
  and is trustworthy.
* ``operation`` is a free-form ``VARCHAR(16)`` rather than a Postgres
  enum (§4 rule #7). Values are ``INSERT`` / ``UPDATE`` / ``DELETE``.
  Code that branches on this should use ``Literal[…]`` annotations.
* ``recorded_at`` has ``server_default=now()`` so a direct SQL insert
  (e.g., a backfill script) still produces a sensible timestamp.

Common queries (see CLAUDE.md §10 for full examples):

    -- everything one actor did in the last hour
    SELECT * FROM event_log
    WHERE actor_id = :actor_id AND recorded_at > now() - interval '1 hour'
    ORDER BY recorded_at DESC;

    -- the full life of one entity
    SELECT operation, recorded_at FROM event_log
    WHERE entity_id = :id ORDER BY recorded_at;

When modifying
--------------
* Indexes on ``entity_type``, ``entity_id``, ``actor_id``, ``correlation_id``
  exist because those are the query axes — keep them.
* Don't add columns that derive from the version row (the source state).
  This table is intentionally narrow and additive; the wide data lives
  in the companion version tables.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import DateTime, func
from sqlmodel import Field, SQLModel

from app.data.ids import new_id

__all__ = ["EventLog"]


class EventLog(SQLModel, table=True):
    __tablename__ = "event_log"  # type: ignore[assignment]

    event_id: UUID = Field(default_factory=new_id, primary_key=True)
    entity_type: str = Field(index=True, max_length=64)
    entity_id: UUID = Field(index=True)
    version_id: UUID
    operation: str = Field(max_length=16)  # INSERT | UPDATE | DELETE
    correlation_id: UUID | None = Field(default=None, index=True)
    actor_id: UUID | None = Field(default=None, index=True)
    recorded_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_type=DateTime(timezone=True),  # type: ignore[arg-type]
        sa_column_kwargs={"server_default": func.now(), "nullable": False},
    )
