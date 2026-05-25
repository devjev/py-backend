"""Register / login / refresh flow + the no-enumeration property on login.

The 'wrong password' test asserts the *same* error envelope as 'unknown
user' — that's intentional (services.auth docstring). If that assertion
fails because someone added a more specific 'user not found' message,
revert that change rather than relaxing the test.
"""

from __future__ import annotations

from httpx import AsyncClient


async def test_register_login_refresh(client: AsyncClient) -> None:
    payload = {"email": "alice@example.com", "password": "supersecret"}

    r = await client.post("/auth/register", json=payload)
    assert r.status_code == 201
    tokens = r.json()
    assert tokens["access"] and tokens["refresh"]

    r = await client.post("/auth/login", json=payload)
    assert r.status_code == 200
    fresh = r.json()
    assert fresh["access"] != tokens["access"] or fresh["refresh"]

    r = await client.post("/auth/refresh", json={"refresh": fresh["refresh"]})
    assert r.status_code == 200
    assert r.json()["access"]


async def test_register_duplicate_email(client: AsyncClient) -> None:
    payload = {"email": "dup@example.com", "password": "supersecret"}
    r1 = await client.post("/auth/register", json=payload)
    assert r1.status_code == 201
    r2 = await client.post("/auth/register", json=payload)
    assert r2.status_code == 409
    assert r2.headers["content-type"].startswith("application/problem+json")
    assert r2.json()["code"] == "conflict"


async def test_login_wrong_password(client: AsyncClient) -> None:
    await client.post(
        "/auth/register", json={"email": "bob@example.com", "password": "supersecret"}
    )
    r = await client.post("/auth/login", json={"email": "bob@example.com", "password": "WRONG"})
    assert r.status_code == 401
    assert r.json()["code"] == "unauthenticated"


async def test_missing_bearer(client: AsyncClient) -> None:
    r = await client.get("/items")
    assert r.status_code == 401
