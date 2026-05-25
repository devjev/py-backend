"""Items CRUD + soft-delete + ownership isolation + cursor pagination.

The ownership test asserts ``404`` (not ``403``) when bob reads alice's
item — that's the no-existence-leak rule (services/items.py docstring).
If you "tighten" it to 403, you've made the API leakier, not stricter.
"""

from __future__ import annotations

from httpx import AsyncClient


async def test_items_crud(authed_client: AsyncClient) -> None:
    # Create
    r = await authed_client.post("/items", json={"name": "first", "payload": {"x": 1}})
    assert r.status_code == 201, r.text
    item = r.json()
    item_id = item["entity_id"]
    assert item["name"] == "first"
    assert item["payload"] == {"x": 1}

    # Get
    r = await authed_client.get(f"/items/{item_id}")
    assert r.status_code == 200
    assert r.json()["entity_id"] == item_id

    # Patch
    r = await authed_client.patch(f"/items/{item_id}", json={"name": "renamed"})
    assert r.status_code == 200
    assert r.json()["name"] == "renamed"

    # List
    r = await authed_client.get("/items")
    assert r.status_code == 200
    body = r.json()
    assert len(body["data"]) == 1
    assert body["next_cursor"] is None

    # Soft delete
    r = await authed_client.delete(f"/items/{item_id}")
    assert r.status_code == 204
    # Default list excludes deleted
    r = await authed_client.get("/items")
    assert r.json()["data"] == []
    # Including deleted shows it
    r = await authed_client.get("/items?include_deleted=true")
    assert len(r.json()["data"]) == 1

    # Restore
    r = await authed_client.post(f"/items/{item_id}/restore")
    assert r.status_code == 200
    assert r.json()["deleted_at"] is None


async def test_items_ownership_isolated(client: AsyncClient) -> None:
    # alice creates an item
    await client.post(
        "/auth/register", json={"email": "alice@example.com", "password": "supersecret"}
    )
    a_login = (
        await client.post(
            "/auth/login", json={"email": "alice@example.com", "password": "supersecret"}
        )
    ).json()
    a_headers = {"authorization": f"Bearer {a_login['access']}"}
    created = (await client.post("/items", json={"name": "alice-item"}, headers=a_headers)).json()
    alice_item_id = created["entity_id"]

    # bob registers and tries to read alice's item — should 404, never 403.
    await client.post(
        "/auth/register", json={"email": "bob@example.com", "password": "supersecret"}
    )
    b_login = (
        await client.post(
            "/auth/login", json={"email": "bob@example.com", "password": "supersecret"}
        )
    ).json()
    b_headers = {"authorization": f"Bearer {b_login['access']}"}
    r = await client.get(f"/items/{alice_item_id}", headers=b_headers)
    assert r.status_code == 404


async def test_items_pagination(authed_client: AsyncClient) -> None:
    for i in range(5):
        r = await authed_client.post("/items", json={"name": f"item-{i}"})
        assert r.status_code == 201

    r = await authed_client.get("/items?limit=2")
    body = r.json()
    assert len(body["data"]) == 2
    assert body["next_cursor"] is not None

    r = await authed_client.get(f"/items?limit=2&cursor={body['next_cursor']}")
    body2 = r.json()
    assert len(body2["data"]) == 2
    assert body2["data"][0]["entity_id"] != body["data"][0]["entity_id"]
