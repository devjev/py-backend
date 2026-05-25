"""Liveness, readiness, and request-id propagation."""

from __future__ import annotations

from httpx import AsyncClient


async def test_healthz(client: AsyncClient) -> None:
    resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_readyz(client: AsyncClient) -> None:
    resp = await client.get("/readyz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_request_id_echoed(client: AsyncClient) -> None:
    resp = await client.get("/healthz", headers={"x-request-id": "fixed-id"})
    assert resp.headers["x-request-id"] == "fixed-id"
