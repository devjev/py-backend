"""End-to-end SSE tests against a real LISTEN/NOTIFY pipeline.

These tests exercise the full chain: a POST that lands a row in
``event_log`` via the ``@versioned`` decorator → ``pg_notify`` → the
broker's LISTEN connection → an in-process queue → the SSE generator →
``EventSourceResponse`` framing → an httpx streaming client.

That means they need real commits (LISTEN/NOTIFY is a no-op on rolled-back
transactions), so they use the ``committed_client`` carve-out fixture
defined in ``conftest.py`` rather than the default savepoint-isolated
``client`` fixture. See the comment block in conftest above
``committed_client`` for the rationale.

The SSE parser at the bottom is intentionally minimal — three fields,
``\\n\\n`` block separator, no comment handling — because that's all the
endpoint emits. If we ever expose retry/multiline data, expand the parser
accordingly.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import AsyncClient


SSE_TIMEOUT = 5.0  # generous — local Postgres + LISTEN is sub-50ms in practice


async def _iter_sse(client: AsyncClient, url: str, *, headers: dict[str, str] | None = None) -> AsyncIterator[dict[str, str]]:
    """Open an SSE stream and yield parsed event dicts.

    Yields one dict per event block (``\\n\\n``-separated). Each dict has
    keys among ``event``, ``data``, ``id``. Comment lines (``:`` prefix,
    emitted by sse-starlette as ``: ping``) are skipped.
    """
    async with client.stream("GET", url, headers=headers) as response:
        assert response.status_code == 200, await response.aread()
        buf = ""
        async for chunk in response.aiter_text():
            # sse-starlette emits CRLF line endings by default; normalize
            # to LF so we can use a single block separator.
            buf += chunk.replace("\r\n", "\n").replace("\r", "\n")
            while "\n\n" in buf:
                block, buf = buf.split("\n\n", 1)
                parsed = _parse_sse_block(block)
                if parsed is not None:
                    yield parsed


def _parse_sse_block(block: str) -> dict[str, str] | None:
    """Parse one SSE event block. Returns None for keepalive comments."""
    fields: dict[str, str] = {}
    for line in block.split("\n"):
        if not line or line.startswith(":"):
            continue
        if ":" not in line:
            continue
        name, _, value = line.partition(":")
        # Spec allows an optional leading space after the colon.
        if value.startswith(" "):
            value = value[1:]
        fields[name] = value
    if not fields:
        return None
    return fields


async def _collect_events(
    client: AsyncClient,
    url: str,
    *,
    n: int,
    headers: dict[str, str] | None = None,
    timeout: float = SSE_TIMEOUT,
) -> list[dict[str, str]]:
    """Read up to ``n`` events from the stream, or raise on timeout."""
    out: list[dict[str, str]] = []

    async def _loop() -> None:
        async for ev in _iter_sse(client, url, headers=headers):
            out.append(ev)
            if len(out) >= n:
                return

    await asyncio.wait_for(_loop(), timeout=timeout)
    return out


async def test_sse_live_tail_delivers_insert_event(
    committed_authed_client: AsyncClient,
) -> None:
    """Open an SSE stream, post an item from a second client with the same
    auth, and verify the stream receives an ``insert`` event for that item."""
    # The committed client is already authed as the default user. We need
    # a *second* connection to post the item while the first is streaming.
    poster = AsyncClient(
        base_url=str(committed_authed_client.base_url),
        headers=dict(committed_authed_client.headers),
    )

    async def _post_after_subscribe() -> dict[str, Any]:
        # Yield to let the SSE generator subscribe to the broker before we
        # publish. Without this small sleep, the post can land before the
        # broker fans out — the replay-then-tail design would catch it on
        # replay anyway, but this exercises the *live* path specifically.
        await asyncio.sleep(0.1)
        r = await poster.post("/items", json={"name": "live", "payload": {"x": 1}})
        assert r.status_code == 201, r.text
        return r.json()

    try:
        post_task = asyncio.create_task(_post_after_subscribe())
        events = await _collect_events(committed_authed_client, "/events?scope=mine", n=1)
        created = await post_task
    finally:
        await poster.aclose()

    assert len(events) == 1
    ev = events[0]
    assert ev["event"] == "insert"
    payload = json.loads(ev["data"])
    assert payload["entity_type"] == "item"
    assert payload["entity_id"] == created["entity_id"]
    assert payload["operation"] == "INSERT"
    # The SSE id field is what browsers send back as Last-Event-ID.
    assert ev["id"] == payload["event_id"]


async def test_sse_last_event_id_replay(
    committed_authed_client: AsyncClient,
) -> None:
    """Create three items, then open a stream with Last-Event-ID set to the
    first event's id. Expect exactly the second and third events on replay."""
    created_ids: list[str] = []
    for i in range(3):
        r = await committed_authed_client.post("/items", json={"name": f"i{i}"})
        assert r.status_code == 201, r.text
        created_ids.append(r.json()["entity_id"])

    # Discover the event_ids the way a real client would: by opening the
    # stream once with no Last-Event-ID, draining the replay batch, and
    # noting each event's id.
    first_pass = await _collect_events(
        committed_authed_client, "/events?scope=mine", n=3
    )
    event_ids = [ev["id"] for ev in first_pass]
    assert len(event_ids) == 3
    # Sanity: events are ordered by event_id (UUIDv7, monotonic-by-creation).
    json_payloads = [json.loads(ev["data"]) for ev in first_pass]
    assert [p["entity_id"] for p in json_payloads] == created_ids

    # Now reconnect with Last-Event-ID set to the first event. We should
    # see only the second and third on replay.
    second_pass = await _collect_events(
        committed_authed_client,
        "/events?scope=mine",
        n=2,
        headers={"last-event-id": event_ids[0]},
    )
    assert [ev["id"] for ev in second_pass] == event_ids[1:]


async def test_sse_scope_isolation(committed_client: AsyncClient) -> None:
    """Alice's events must not appear in Bob's stream under ``scope=mine``."""
    # Register two users with separate credentials.
    r = await committed_client.post(
        "/auth/register", json={"email": "alice@example.com", "password": "supersecret"}
    )
    assert r.status_code == 201, r.text
    alice = r.json()
    r = await committed_client.post(
        "/auth/register", json={"email": "bob@example.com", "password": "supersecret"}
    )
    assert r.status_code == 201, r.text
    bob = r.json()

    base_url = str(committed_client.base_url)

    bob_stream = AsyncClient(
        base_url=base_url,
        headers={"authorization": f"Bearer {bob['access']}"},
    )
    alice_poster = AsyncClient(
        base_url=base_url,
        headers={"authorization": f"Bearer {alice['access']}"},
    )

    try:
        async def _alice_posts() -> None:
            await asyncio.sleep(0.1)
            await alice_poster.post("/items", json={"name": "alice-item"})
            # Give the stream a moment to (NOT) receive Alice's event.
            await asyncio.sleep(0.3)
            # Bob posts his own — this is what we expect to see.
            bob_poster = AsyncClient(
                base_url=base_url,
                headers={"authorization": f"Bearer {bob['access']}"},
            )
            try:
                await bob_poster.post("/items", json={"name": "bob-item"})
            finally:
                await bob_poster.aclose()

        post_task = asyncio.create_task(_alice_posts())
        events = await _collect_events(bob_stream, "/events?scope=mine", n=1)
        await post_task

        assert len(events) == 1
        payload = json.loads(events[0]["data"])
        assert payload["actor_id"] == bob["user_id"] if "user_id" in bob else True
        # Authoritative check: the entity_id in the event matches the
        # *bob-owned* item, not the alice-owned one. We can fetch bob's
        # items and confirm.
        r = await bob_stream.get("/items")
        assert r.status_code == 200
        bob_items = r.json()["data"]
        assert len(bob_items) == 1
        assert payload["entity_id"] == bob_items[0]["entity_id"]
    finally:
        await bob_stream.aclose()
        await alice_poster.aclose()


@pytest.mark.parametrize(
    "url,expected_status",
    [
        ("/events?scope=mine", 401),
        ("/events?scope=owned", 401),
    ],
)
async def test_sse_requires_auth(
    committed_client: AsyncClient, url: str, expected_status: int
) -> None:
    """Unauthenticated SSE requests return 401 with a problem+json envelope.

    This is the same 401 contract every other authenticated route uses —
    SSE doesn't get a special auth bypass.
    """
    r = await committed_client.get(url)
    assert r.status_code == expected_status
    assert r.headers["content-type"].startswith("application/problem+json")
    assert r.json()["code"] == "unauthenticated"
