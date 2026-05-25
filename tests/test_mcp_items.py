"""MCP tools reach the same service layer as the REST API.

This is the most important test in the suite: it proves the shared-service-
layer pattern works end-to-end. ``test_mcp_and_rest_share_service_layer``
creates an Item via REST, reads it via MCP, updates it via MCP, and reads
the update back via REST — same connection, same data, two transports.

If this test fails after a refactor, you've probably broken the
service-layer-is-the-single-source rule (CLAUDE.md §3 rule #1).

The auth dependency reads ``MCP_BEARER_TOKEN`` since there's no HTTP
request in scope — see ``mcp/auth.py`` for the dual-source pattern.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

import pytest_asyncio
from fastmcp import FastMCP
from httpx import AsyncClient

from app.mcp.server import build_mcp_server


@pytest_asyncio.fixture
async def mcp_with_token(
    authed_client: AsyncClient,
) -> AsyncIterator[tuple[FastMCP[Any], str]]:
    token = authed_client.headers["authorization"].split(" ", 1)[1]
    os.environ["MCP_BEARER_TOKEN"] = token
    try:
        yield build_mcp_server(), token
    finally:
        os.environ.pop("MCP_BEARER_TOKEN", None)


async def test_mcp_items_create_and_list(mcp_with_token: tuple[FastMCP[Any], str]) -> None:
    mcp, _token = mcp_with_token

    created = await mcp.call_tool("items_create", {"name": "via-mcp", "payload": {"x": 1}})
    assert created.structured_content is not None
    body = created.structured_content
    assert body["name"] == "via-mcp"

    listed = await mcp.call_tool("items_list", {})
    assert listed.structured_content is not None
    names = [i["name"] for i in listed.structured_content["data"]]
    assert "via-mcp" in names


async def test_mcp_and_rest_share_service_layer(
    authed_client: AsyncClient, mcp_with_token: tuple[FastMCP[Any], str]
) -> None:
    mcp, _token = mcp_with_token

    # Create via REST.
    r = await authed_client.post("/items", json={"name": "from-rest"})
    rest_id = r.json()["entity_id"]

    # Read via MCP.
    fetched = await mcp.call_tool("items_get", {"item_id": rest_id})
    assert fetched.structured_content is not None
    assert fetched.structured_content["name"] == "from-rest"

    # Update via MCP, read via REST.
    await mcp.call_tool("items_update", {"item_id": rest_id, "name": "from-mcp"})
    r = await authed_client.get(f"/items/{rest_id}")
    assert r.json()["name"] == "from-mcp"
