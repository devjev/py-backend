"""The generic CRUD-of-everything example resource.

Role
----
A pedagogical model: one table that exercises every modeling pattern the
codebase teaches — ownership, soft delete, JSONB payload, and
``@versioned`` audit. When adding a real resource, this is the closest
template; copy its shape (services + routers + MCP tools) wherever it
maps to the new domain.

Decisions / tradeoffs
---------------------
* ``owner_id: UUID`` references ``user_account.entity_id`` *by convention*,
  not by FK constraint. CLAUDE.md §4 rule #3 — application enforces
  integrity. The ``index=True`` is the only thing the database actually
  cares about (and it's there because of §4 rule #10).
* ``payload`` is JSONB on Postgres (``with_variant``), generic JSON on
  other dialects so the model can still load under any backend. This
  illustrates §4 rule #6: payload exists *because* item shape is
  user-defined and we don't have a stable column set. The moment a
  specific key gets queried, promote it to a column.
* ``deleted_at: datetime | None`` for soft delete. Default service queries
  exclude rows where this is non-null; ``items_restore``/``items_purge``
  are explicit operations. CLAUDE.md §4 rule #4.
* ``@versioned`` because items are user-mutable business data with a
  reasonable history use case. CLAUDE.md §4 rule #5. The companion table
  is ``item_version``; cross-entity index is ``event_log``.

When modifying
--------------
* If you find yourself adding fields to ``payload`` rather than as
  columns, ask whether they should be columns. CLAUDE.md §4 rule #6 +
  rule #9.
* If you remove ``@versioned``, the existing ``item_version`` rows
  remain orphaned. Either migrate them to a generic ``deleted_versions``
  archive or drop the table explicitly — decide before merging.
* Adding NOT NULL columns to a ``@versioned`` table is a careful move
  because the companion mirrors the source. New required fields must have
  sensible defaults or you'll break old-row reads of history.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import JSON, DateTime
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field

from app.data.base import BaseEntity
from app.data.meta import versioned

__all__ = ["Item"]


# JSONB on Postgres, generic JSON elsewhere — keeps the model loadable
# under any dialect (the schema bootstrap, autogen migrations, and the
# Postgres-only runtime path all need to compile this column type).
_JSON_TYPE = JSON().with_variant(JSONB(), "postgresql")


@versioned
class Item(BaseEntity, table=True):
    __tablename__ = "item"  # type: ignore[assignment]

    owner_id: UUID = Field(index=True)  # no FK — see CLAUDE.md §4 rule #3
    name: str = Field(max_length=255)
    payload: dict[str, Any] = Field(
        default_factory=dict,
        sa_type=_JSON_TYPE,  # type: ignore[arg-type]
        sa_column_kwargs={"nullable": False},
    )
    deleted_at: datetime | None = Field(
        default=None,
        sa_type=DateTime(timezone=True),  # type: ignore[arg-type]
        sa_column_kwargs={"index": True},
    )
