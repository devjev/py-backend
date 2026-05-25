"""Shared SQLModel mixin for every persistent entity.

Role
----
``BaseEntity`` is the only abstract class every table-mapped model inherits
from. It guarantees that **every entity in the codebase has the same three
columns**: ``entity_id`` (UUIDv7 PK), ``created_at``, ``updated_at`` (both
timestamptz). That uniformity is what the rest of the codebase relies on —
the audit decorator, cursor pagination, the test fixtures, every service.

Decisions / tradeoffs
---------------------
* Column name ``entity_id`` rather than ``id``. ``id`` shadows Python's
  builtin, collides with audit-decorator machinery, and conflicts with
  Pydantic field naming. The verbosity is intentional.
* ``timestamptz`` (``DateTime(timezone=True)``) not ``timestamp``. Postgres
  ``TIMESTAMP WITHOUT TIME ZONE`` is a footgun; the project never uses it.
* ``server_default=func.now()`` for both timestamps so a direct SQL insert
  (e.g., a migration backfill or psql session) still gets sensible values.
* ``default_factory=_utcnow`` on the Python side so newly-constructed ORM
  instances have a value *before* INSERT — useful for logging, for tests
  that read attributes before flushing, and for clients that surface the
  timestamp without round-tripping.
* ``updated_at`` carries ``onupdate=func.now()`` so server-side updates also
  refresh it; you don't have to set it in the service layer.
* We pass ``sa_type=`` + ``sa_column_kwargs=`` instead of ``sa_column=``.
  Passing a fully-constructed ``Column`` instance through ``sa_column=``
  shares the *same* Column object across every subclass, which raises
  ``ArgumentError: Column object 'created_at' already assigned to Table``
  as soon as you have more than one entity. ``sa_column_kwargs`` lets
  SQLModel build a fresh Column per subclass.

When modifying
--------------
* Adding a column here adds it to *every* table in the codebase. Think
  twice — it's almost never the right move; usually the right column
  belongs on a specific model.
* If you change the PK strategy, the audit decorator (``data/meta/versioned.py``)
  also needs an update — it mirrors source columns and treats ``entity_id``
  specially.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import DateTime, func
from sqlmodel import Field, SQLModel

from .ids import new_id

__all__ = ["BaseEntity"]


def _utcnow() -> datetime:
    """UTC clock for Python-side default values. Tests can monkeypatch this
    if they need deterministic timestamps."""
    return datetime.now(UTC)


class BaseEntity(SQLModel):
    """Mixin for persistent entities. Subclass with ``table=True`` to materialize.

    Do not instantiate directly. Do not pass ``sa_column=Column(...)`` when
    overriding these fields in subclasses — see module docstring for why.
    """

    entity_id: UUID = Field(default_factory=new_id, primary_key=True)
    created_at: datetime = Field(
        default_factory=_utcnow,
        sa_type=DateTime(timezone=True),  # type: ignore[arg-type]
        sa_column_kwargs={"server_default": func.now(), "nullable": False},
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_type=DateTime(timezone=True),  # type: ignore[arg-type]
        sa_column_kwargs={
            "server_default": func.now(),
            "onupdate": func.now(),
            "nullable": False,
        },
    )
