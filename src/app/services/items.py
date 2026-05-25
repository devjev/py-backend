"""Item service — the shared business logic for the example resource.

Role
----
Every operation on Items goes through here. ``app/api/items.py`` (REST)
and ``app/mcp/items.py`` (MCP tools) are thin adapters that call these
functions. **No business logic lives outside this module** — that's
CLAUDE.md §3 rule #1 made concrete for one resource.

Decisions / tradeoffs
---------------------
* Plain async functions. No service class, no repository layer. The
  ``AsyncSession`` *is* the repository. Adding an indirection (Repo →
  Service → Router) is the kind of premature abstraction that hurts AI
  agents trying to follow the code.
* All functions take the session as the first positional argument and
  the rest as keyword-only. This makes call sites explicit and stops
  arg-order mistakes (e.g., swapping ``actor_id`` and ``owner_id``).
* Inputs are typed Pydantic models (``ItemCreate``, ``ItemUpdate``);
  outputs are the ORM ``Item`` instance. The adapter (router or tool)
  is responsible for serialising to a response shape — services stay
  framework-free.
* Ownership check returns ``NotFoundError`` (404) for other users'
  resources, never ``PermissionDeniedError`` (403). This avoids leaking
  the existence of resources you don't own.
* Soft delete via ``deleted_at``. ``get_item`` and ``list_items`` filter
  it out by default; ``include_deleted`` flips that for explicit history
  reads. ``restore_item`` clears the timestamp; ``purge_item`` does a
  hard delete and is admin-only.
* Cursor pagination via UUIDv7. ``list_items`` orders by ``entity_id``
  (time-sortable) and uses ``WHERE entity_id > cursor LIMIT n+1`` —
  ``n+1`` is the "is there a next page?" probe.

When modifying
--------------
* New operations: add an async function here, then a thin wrapper in
  both the REST router and the MCP tool module. Don't add
  business logic to either adapter.
* Audit: nothing in this file calls ``set_change_context``. Adapters
  do that. If you violate this, the audit trail will lose ``actor_id``.
* ``purge_item`` requires ``actor_is_admin=True``. There is currently
  no admin role in the User model — the flag is forced by callers
  (the REST router doesn't expose this operation at all). Add a real
  role/permission check before exposing this.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from app.data.ids import decode_cursor, encode_cursor
from app.data.model import Item
from app.errors import NotFoundError, PermissionDeniedError, ValidationError

__all__ = [
    "ItemCreate",
    "ItemUpdate",
    "Page",
    "list_items",
    "get_item",
    "create_item",
    "update_item",
    "soft_delete_item",
    "restore_item",
    "purge_item",
]

# Upper bound on a single page. Higher than this and the client should
# paginate; lower than 50 is the default to keep responses snappy.
_MAX_LIMIT = 200


class ItemCreate(BaseModel):
    """Inbound shape for creating an Item. Validated at the adapter boundary."""

    name: str = Field(min_length=1, max_length=255)
    payload: dict[str, Any] = Field(default_factory=dict)


class ItemUpdate(BaseModel):
    """PATCH semantics — only provided fields change. ``None`` means
    "leave this field alone," not "set to null"."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class Page:
    """One page of list results plus an opaque cursor for the next page.

    ``next_cursor`` is ``None`` when there are no more rows. Callers MUST
    treat the cursor as opaque — see ``data/ids.py`` for the contract.
    """

    items: list[Item]
    next_cursor: str | None


async def list_items(
    session: AsyncSession,
    *,
    owner_id: UUID,
    limit: int = 50,
    cursor: str | None = None,
    include_deleted: bool = False,
) -> Page:
    """List items owned by ``owner_id``, ordered by id (chronological).

    Returns ``limit`` items plus a cursor if more exist. ``include_deleted``
    flips the default soft-delete filter for history views.
    """
    if limit < 1 or limit > _MAX_LIMIT:
        raise ValidationError(f"limit must be between 1 and {_MAX_LIMIT}.")

    stmt = select(Item).where(Item.owner_id == owner_id).order_by(Item.entity_id)
    if not include_deleted:
        stmt = stmt.where(Item.deleted_at.is_(None))  # type: ignore[union-attr]
    if cursor:
        try:
            after = decode_cursor(cursor)
        except ValueError as e:
            raise ValidationError("Invalid cursor.") from e
        stmt = stmt.where(Item.entity_id > after)
    # +1 is the next-page probe: fetch one more than we'll return so we
    # know whether to emit a cursor.
    stmt = stmt.limit(limit + 1)

    rows = (await session.execute(stmt)).scalars().all()
    has_more = len(rows) > limit
    page = list(rows[:limit])
    next_cursor = encode_cursor(page[-1].entity_id) if has_more and page else None
    return Page(items=page, next_cursor=next_cursor)


async def get_item(
    session: AsyncSession,
    *,
    owner_id: UUID,
    item_id: UUID,
    include_deleted: bool = False,
) -> Item:
    """Fetch one item with ownership + soft-delete enforcement.

    Returns 404 (``NotFoundError``) for missing, soft-deleted (when
    ``include_deleted=False``), and other-owner cases. The other-owner
    case being 404 not 403 is deliberate — see module docstring.
    """
    item = await session.get(Item, item_id)
    if item is None:
        raise NotFoundError(f"Item {item_id} not found.")
    if item.owner_id != owner_id:
        raise NotFoundError(f"Item {item_id} not found.")
    if item.deleted_at is not None and not include_deleted:
        raise NotFoundError(f"Item {item_id} not found.")
    return item


async def create_item(
    session: AsyncSession,
    *,
    owner_id: UUID,
    payload: ItemCreate,
) -> Item:
    """Insert a new Item. The ``@versioned`` decorator fires here to write
    the first ``item_version`` row and the corresponding ``event_log``."""
    item = Item(owner_id=owner_id, name=payload.name, payload=payload.payload)
    session.add(item)
    await session.flush()
    return item


async def update_item(
    session: AsyncSession,
    *,
    owner_id: UUID,
    item_id: UUID,
    payload: ItemUpdate,
) -> Item:
    """PATCH-style update. Only fields with a non-None value in ``payload``
    are touched."""
    item = await get_item(session, owner_id=owner_id, item_id=item_id)
    if payload.name is not None:
        item.name = payload.name
    if payload.payload is not None:
        item.payload = payload.payload
    session.add(item)
    await session.flush()
    return item


async def soft_delete_item(
    session: AsyncSession,
    *,
    owner_id: UUID,
    item_id: UUID,
) -> Item:
    """Mark deleted by setting ``deleted_at``. This fires ``@versioned``'s
    ``after_update`` (not ``after_delete``) — so the event_log entry is
    an UPDATE, not a DELETE. Real DELETEs only come from ``purge_item``.
    """
    item = await get_item(session, owner_id=owner_id, item_id=item_id)
    item.deleted_at = datetime.now(UTC)
    session.add(item)
    await session.flush()
    return item


async def restore_item(
    session: AsyncSession,
    *,
    owner_id: UUID,
    item_id: UUID,
) -> Item:
    """Undo a soft delete. No-op if not deleted, so it's safe to call
    repeatedly."""
    item = await get_item(session, owner_id=owner_id, item_id=item_id, include_deleted=True)
    if item.deleted_at is None:
        return item
    item.deleted_at = None
    session.add(item)
    await session.flush()
    return item


async def purge_item(
    session: AsyncSession,
    *,
    owner_id: UUID,
    item_id: UUID,
    actor_is_admin: bool = False,
) -> None:
    """Hard delete. Reserved for admin/compliance flows — never default.

    Fires ``@versioned``'s ``after_delete``, producing a DELETE entry in
    ``event_log``. Caller must explicitly pass ``actor_is_admin=True``;
    not currently exposed via the REST router (no admin role yet).
    """
    item = await get_item(session, owner_id=owner_id, item_id=item_id, include_deleted=True)
    if not actor_is_admin:
        raise PermissionDeniedError("Purge requires admin privileges.")
    await session.delete(item)
    await session.flush()
