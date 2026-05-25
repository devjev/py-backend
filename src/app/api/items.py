"""``/items`` HTTP endpoints — thin adapter over ``app.services.items``.

Role
----
The canonical example of "dumb router on top of a service." Every route
here is two lines: validate inputs (via Pydantic body / query types),
call the service, validate-and-return the response.

The exact same operations are exposed via MCP tools in
``app/mcp/items.py`` — both adapters call the same service functions.
That's CLAUDE.md §3 rule #1 demonstrated end-to-end.

Decisions / tradeoffs
---------------------
* ``ItemRead`` (the response model) lives here, not in the service.
  Response shaping is an HTTP concern — services return ORM objects.
* ``operation_id`` is set on every route. Without it, generated client
  SDKs name methods like ``list_items_items_get`` (path + method
  noise). With it, names match the service's verbs.
* ``model_config = ConfigDict(from_attributes=True)`` lets us pass an
  ORM ``Item`` straight into ``ItemRead.model_validate``. No
  hand-mapping of fields, but also no accidental exposure of fields not
  declared on ``ItemRead`` (notably ``Item._version_table``).
* ``include_deleted`` is a query parameter, not a separate endpoint.
  History is the same resource at a different filter setting.
* DELETE returns 204. Restore returns the (now-undeleted) item.

When modifying
--------------
* Adding a new endpoint: define request/response models, call the
  service, return. If you write a ``for`` loop or a conditional that
  isn't ``response.status_code = ...``, push it into the service.
* New response fields: add them to ``ItemRead``. Don't expose anything
  the service didn't return — services own the data contract.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Query, status
from pydantic import BaseModel, ConfigDict

from app.deps import CurrentUserDep, SessionDep
from app.services import items as items_service

router = APIRouter()


class ItemRead(BaseModel):
    """Outbound shape for one Item. Everything in here is safe to return —
    fields not present here are *not* exposed."""

    model_config = ConfigDict(from_attributes=True)

    entity_id: UUID
    owner_id: UUID
    name: str
    payload: dict[str, Any]
    deleted_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ItemPage(BaseModel):
    """List response envelope. ``next_cursor`` is null when there are no
    more pages — clients should treat it as opaque."""

    data: list[ItemRead]
    next_cursor: str | None = None


@router.get("", response_model=ItemPage, operation_id="items_list")
async def list_items(
    user: CurrentUserDep,
    session: SessionDep,
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = Query(None),
    include_deleted: bool = Query(False),
) -> ItemPage:
    page = await items_service.list_items(
        session,
        owner_id=user.entity_id,
        limit=limit,
        cursor=cursor,
        include_deleted=include_deleted,
    )
    return ItemPage(
        data=[ItemRead.model_validate(i) for i in page.items],
        next_cursor=page.next_cursor,
    )


@router.post(
    "",
    response_model=ItemRead,
    status_code=status.HTTP_201_CREATED,
    operation_id="items_create",
)
async def create_item(
    body: items_service.ItemCreate,
    user: CurrentUserDep,
    session: SessionDep,
) -> ItemRead:
    item = await items_service.create_item(session, owner_id=user.entity_id, payload=body)
    return ItemRead.model_validate(item)


@router.get("/{item_id}", response_model=ItemRead, operation_id="items_get")
async def get_item(
    item_id: UUID,
    user: CurrentUserDep,
    session: SessionDep,
) -> ItemRead:
    item = await items_service.get_item(session, owner_id=user.entity_id, item_id=item_id)
    return ItemRead.model_validate(item)


@router.patch("/{item_id}", response_model=ItemRead, operation_id="items_update")
async def update_item(
    item_id: UUID,
    body: items_service.ItemUpdate,
    user: CurrentUserDep,
    session: SessionDep,
) -> ItemRead:
    item = await items_service.update_item(
        session, owner_id=user.entity_id, item_id=item_id, payload=body
    )
    return ItemRead.model_validate(item)


@router.delete(
    "/{item_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    operation_id="items_soft_delete",
)
async def delete_item(
    item_id: UUID,
    user: CurrentUserDep,
    session: SessionDep,
) -> None:
    # 204 No Content — DELETE never returns a body in this codebase.
    await items_service.soft_delete_item(session, owner_id=user.entity_id, item_id=item_id)


@router.post("/{item_id}/restore", response_model=ItemRead, operation_id="items_restore")
async def restore_item(
    item_id: UUID,
    user: CurrentUserDep,
    session: SessionDep,
) -> ItemRead:
    item = await items_service.restore_item(session, owner_id=user.entity_id, item_id=item_id)
    return ItemRead.model_validate(item)
