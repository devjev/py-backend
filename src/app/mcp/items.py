"""MCP tools for Items — dumb adapters over ``services.items``.

Role
----
The MCP-tool mirror of ``app/api/items.py``. Each tool: open a session
via ``session_scope``, resolve the current user, call the service,
return a JSON-serializable dict. **No business logic here.**

This module exists for one reason only: to prove (and demonstrate) that
the same service layer powers two transports. If you find yourself
writing logic here that doesn't exist in the REST router, you're either
adding something REST should have too, or you're putting logic in the
wrong layer.

Decisions / tradeoffs
---------------------
* ``session_scope()`` context manager, *not* ``async for session in
  get_session():``. The ``async for`` form skips the post-yield commit
  if you ``return`` inside the loop — a real "writes silently
  disappear" footgun. ``session_scope`` is the safe shape.
* Returns are plain dicts (via ``_serialize``), not Pydantic models.
  FastMCP serialises them to JSON; an intermediate Pydantic model
  would buy us nothing here.
* UUID args come in as strings (MCP wire format). Parse with
  ``UUID(item_id)`` at the boundary; the service signature requires
  the strong type.
* ``Field(...)`` parameter annotations drive the MCP input-schema
  generation. Bounds (``min_length``, ``ge``, ``le``) appear in the
  tool's published schema so well-behaved clients won't even send
  invalid input.

When modifying
--------------
* Adding a tool: write the service function first, then a wrapper
  here. The tool body should fit in ~10 lines.
* Don't access the ``Item`` ORM instance after closing the session.
  ``expire_on_commit=False`` (set in ``database.py``) makes this safer
  than the default, but it's still a sharp edge. Serialise inside the
  ``async with`` block.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastmcp import FastMCP
from pydantic import Field

from app.data.database import session_scope
from app.data.model import Item
from app.mcp.auth import resolve_current_user
from app.services import items as items_service

__all__ = ["register_item_tools"]


def _serialize(item: Item) -> dict[str, Any]:
    """ORM Item → JSON-safe dict. Mirrors the field set exposed by
    ``app/api/items.py:ItemRead``, intentionally — keep them in sync."""
    return {
        "entity_id": str(item.entity_id),
        "owner_id": str(item.owner_id),
        "name": item.name,
        "payload": item.payload,
        "deleted_at": item.deleted_at.isoformat() if item.deleted_at else None,
        "created_at": item.created_at.isoformat(),
        "updated_at": item.updated_at.isoformat(),
    }


def register_item_tools(mcp: FastMCP[Any]) -> None:
    """Attach the items_* tool family to a FastMCP server.

    Called from ``app/mcp/server.py:build_mcp_server`` during composition.
    The decorator side-effects register each inner function as a tool;
    pyright sees them as unused, which is why the package-level
    ``reportUnusedFunction`` is disabled in ``pyrightconfig.json``.
    """

    @mcp.tool(name="items_list")
    async def items_list(
        limit: int = Field(50, ge=1, le=200),
        cursor: str | None = None,
        include_deleted: bool = False,
    ) -> dict[str, Any]:
        """List items owned by the authenticated user. Cursor-paginated."""
        async with session_scope() as session:
            user = await resolve_current_user(session)
            page = await items_service.list_items(
                session,
                owner_id=user.entity_id,
                limit=limit,
                cursor=cursor,
                include_deleted=include_deleted,
            )
            return {
                "data": [_serialize(i) for i in page.items],
                "next_cursor": page.next_cursor,
            }

    @mcp.tool(name="items_get")
    async def items_get(item_id: str) -> dict[str, Any]:
        """Fetch one item by id."""
        async with session_scope() as session:
            user = await resolve_current_user(session)
            item = await items_service.get_item(
                session, owner_id=user.entity_id, item_id=UUID(item_id)
            )
            return _serialize(item)

    @mcp.tool(name="items_create")
    async def items_create(
        name: str = Field(min_length=1, max_length=255),
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a new item owned by the authenticated user."""
        async with session_scope() as session:
            user = await resolve_current_user(session)
            item = await items_service.create_item(
                session,
                owner_id=user.entity_id,
                payload=items_service.ItemCreate(name=name, payload=payload or {}),
            )
            return _serialize(item)

    @mcp.tool(name="items_update")
    async def items_update(
        item_id: str,
        name: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Patch an item. Only provided fields change."""
        async with session_scope() as session:
            user = await resolve_current_user(session)
            item = await items_service.update_item(
                session,
                owner_id=user.entity_id,
                item_id=UUID(item_id),
                payload=items_service.ItemUpdate(name=name, payload=payload),
            )
            return _serialize(item)

    @mcp.tool(name="items_soft_delete")
    async def items_soft_delete(item_id: str) -> dict[str, Any]:
        """Soft-delete an item. Use items_restore to undo."""
        async with session_scope() as session:
            user = await resolve_current_user(session)
            item = await items_service.soft_delete_item(
                session, owner_id=user.entity_id, item_id=UUID(item_id)
            )
            return _serialize(item)

    @mcp.tool(name="items_restore")
    async def items_restore(item_id: str) -> dict[str, Any]:
        """Restore a previously soft-deleted item."""
        async with session_scope() as session:
            user = await resolve_current_user(session)
            item = await items_service.restore_item(
                session, owner_id=user.entity_id, item_id=UUID(item_id)
            )
            return _serialize(item)
