"""``@versioned`` writes event_log + item_version rows correctly.

Specifically:
* INSERT creates one event_log row and one open item_version row.
* UPDATE closes the previous version (sets ``valid_until``) and opens
  a new one.
* Soft delete is an UPDATE — the event_log entry says UPDATE, not
  DELETE. DELETE in event_log means a hard purge, which the test
  suite doesn't exercise.

If the audit decorator is refactored, these are the assertions to
preserve verbatim.
"""

from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def test_create_writes_event_log_and_item_version(
    authed_client: AsyncClient, session: AsyncSession
) -> None:
    r = await authed_client.post("/items", json={"name": "audited"})
    assert r.status_code == 201
    item_id = r.json()["entity_id"]

    # event_log row
    rows = (
        await session.execute(
            text(
                "select operation, entity_type, entity_id, actor_id, correlation_id "
                "from event_log where entity_id = :id"
            ),
            {"id": item_id},
        )
    ).all()
    assert len(rows) == 1
    op, etype, _eid, actor_id, corr_id = rows[0]
    assert op == "INSERT"
    assert etype == "item"
    assert actor_id is not None  # came from the auth dep's change-context
    assert corr_id is not None

    # item_version row
    versions = (
        await session.execute(
            text(
                "select name, valid_until, version_deleted from item_version where entity_id = :id"
            ),
            {"id": item_id},
        )
    ).all()
    assert len(versions) == 1
    name, valid_until, version_deleted = versions[0]
    assert name == "audited"
    assert valid_until is None
    assert version_deleted is False


async def test_update_closes_previous_version(
    authed_client: AsyncClient, session: AsyncSession
) -> None:
    item_id = (await authed_client.post("/items", json={"name": "v1"})).json()["entity_id"]
    await authed_client.patch(f"/items/{item_id}", json={"name": "v2"})

    rows = (
        await session.execute(
            text(
                "select name, valid_until from item_version "
                "where entity_id = :id order by valid_from"
            ),
            {"id": item_id},
        )
    ).all()
    assert len(rows) == 2
    assert rows[0][0] == "v1"
    assert rows[0][1] is not None  # closed
    assert rows[1][0] == "v2"
    assert rows[1][1] is None  # open

    events = (
        await session.execute(
            text("select operation from event_log where entity_id = :id order by recorded_at"),
            {"id": item_id},
        )
    ).all()
    assert [e[0] for e in events] == ["INSERT", "UPDATE"]


async def test_soft_delete_records_delete_event(
    authed_client: AsyncClient, session: AsyncSession
) -> None:
    # Soft delete is a column update — the SQLAlchemy event is "after_update",
    # so we expect an UPDATE entry (not DELETE). DELETE is reserved for purges.
    item_id = (await authed_client.post("/items", json={"name": "doomed"})).json()["entity_id"]
    await authed_client.delete(f"/items/{item_id}")

    ops = [
        r[0]
        for r in (
            await session.execute(
                text("select operation from event_log where entity_id = :id order by recorded_at"),
                {"id": item_id},
            )
        ).all()
    ]
    assert ops == ["INSERT", "UPDATE"]
