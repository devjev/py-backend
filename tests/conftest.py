"""Test fixtures.

Role
----
This file is the load-bearing test infrastructure. The strategy here is
the high-leverage thing AI agents tend to reinvent incorrectly — copy
the shape, don't redesign it. Three properties matter:

1. **Real Postgres**, never SQLite or a mock. Different dialect = different
   bugs in test vs prod.
2. **One DB for the whole session.** Either a testcontainer (default) or
   an existing DB pointed at by ``TEST_DATABASE_URL`` (CI / local-dev
   workflow on machines without Docker).
3. **Per-test SAVEPOINT rollback.** The outer transaction stays open for
   the duration of a test; sessions inside the test create savepoints
   that release on commit, so service code sees its own writes — but
   the outer rollback at teardown wipes everything. No data leaks.

Strategy in one paragraph
-------------------------
The ``database_url`` fixture supplies a Postgres URL (containerized or
env-provided). ``_apply_schema`` (autouse, session-scoped, **sync**)
runs ``drop_all + create_all`` once at session start — in a real
project this is where you'd ``alembic upgrade head`` instead (CLAUDE.md
§13). ``engine`` builds a session-scoped async engine. Per-test,
``db_connection`` opens one connection and begins a transaction; the
``session`` and ``client`` fixtures spawn sessions joined to that
connection as savepoints.

Why session-scoped event loop
-----------------------------
``pyproject.toml`` sets ``asyncio_default_fixture_loop_scope = "session"``
and the test loop to match. Without this, a session-scoped async engine
binds to the first test's loop and every subsequent test crashes with
"task attached to a different loop." This is non-obvious and bites
every async test suite that has session-scoped fixtures.

Why a sync schema-bootstrap fixture
-----------------------------------
``alembic.command.upgrade`` (and any tool that wraps async migrations
in ``asyncio.run``) cannot be called from inside an existing event
loop. The sync fixture keeps the bootstrap out of pytest-asyncio's
loop, so ``asyncio.run`` runs at the top level.

Why patch ``db_module._session_factory``
----------------------------------------
The ``client`` fixture overrides ``deps._session_dep`` for FastAPI
routes — but MCP tools and any direct ``session_scope()`` call inside
test code don't go through FastAPI DI. They use
``app.data.database._session_factory`` directly. Patching that variable
to a savepoint-bound factory routes *both* code paths onto the test
connection, which is what makes the cross-transport tests in
``test_mcp_items.py`` honest.

When modifying
--------------
* If your real project uses a migration tool, replace the ``drop_all +
  create_all`` block in ``_apply_schema`` with that tool's "upgrade to
  head" invocation. Same fixture shape, real schema history.
* If you add a new test client (e.g., a different ASGI app, or a CLI
  runner), it should also share the savepoint connection or you'll see
  weird isolation failures across tests.
* Don't add a "fast tests against SQLite" escape hatch. It's a
  productivity trap — dialect drift bugs go undetected.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlmodel import SQLModel

from app.config import get_settings
from app.data import model as _model  # noqa: F401  # pyright: ignore[reportUnusedImport]


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    """Where the test DB lives. Either provided by env, or a fresh container.

    Setting ``DATABASE_URL`` in the environment here propagates the choice
    to ``app.config.Settings`` once we clear its lru_cache (see
    ``_apply_schema``).
    """
    explicit = os.environ.get("TEST_DATABASE_URL")
    if explicit:
        os.environ["DATABASE_URL"] = explicit
        yield explicit
        return

    # Lazy import: testcontainers pulls in Docker only when we need it.
    from testcontainers.postgres import PostgresContainer

    container = PostgresContainer("postgres:16-alpine", driver="asyncpg")
    container.start()
    try:
        url = container.get_connection_url()
        os.environ["DATABASE_URL"] = url
        yield url
    finally:
        container.stop()


@pytest.fixture(scope="session", autouse=True)
def _apply_schema(database_url: str) -> None:
    """Bring the schema to its target state for the session.

    The reference repo doesn't pick a migration tool — for tests we
    drop+create from ``SQLModel.metadata``. Real projects should invoke
    their chosen tool's "upgrade to head" here so tests run the same
    schema history production does. See CLAUDE.md §13.

    Sync fixture on purpose: see module docstring.
    """
    get_settings.cache_clear()

    async def _reset() -> None:
        engine = create_async_engine(database_url, future=True)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SQLModel.metadata.drop_all)
                await conn.run_sync(SQLModel.metadata.create_all)
        finally:
            await engine.dispose()

    asyncio.run(_reset())


@pytest_asyncio.fixture(scope="session")
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    """One async engine for the whole test session. Disposed at end.

    Session scope is necessary so we don't pay engine-construction cost
    per test, but it requires the session-scoped event loop (see module
    docstring) to be set in pyproject.
    """
    eng = create_async_engine(database_url, future=True, pool_pre_ping=True)
    try:
        yield eng
    finally:
        await eng.dispose()


@pytest_asyncio.fixture
async def db_connection(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """One connection per test, wrapped in an outer transaction that is
    rolled back on teardown — *the* isolation primitive.

    All sessions in the test (the direct ``session`` fixture, the
    overridden FastAPI ``_session_dep``, and the patched MCP factory)
    bind to this connection. Their savepoint commits release inside the
    outer transaction; the outer rollback wipes everything when the
    test ends.
    """
    async with engine.connect() as conn:
        outer = await conn.begin()
        try:
            yield conn
        finally:
            await outer.rollback()


@pytest_asyncio.fixture
async def session(db_connection: AsyncConnection) -> AsyncIterator[AsyncSession]:
    """A direct session for service-level tests.

    ``join_transaction_mode="create_savepoint"`` is the key: calls to
    ``session.commit()`` inside services release a savepoint rather
    than committing the outer transaction. So service code sees its
    own writes (essential for cursor pagination tests, audit tests),
    but the outer rollback still wipes everything.
    """
    factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=db_connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    async with factory() as s:
        yield s


@pytest_asyncio.fixture
async def client(db_connection: AsyncConnection) -> AsyncIterator[AsyncClient]:
    """HTTP test client.

    Two overrides:
    1. ``app.dependency_overrides[deps._session_dep]`` — routes that
       depend on a session get one bound to ``db_connection``.
    2. ``db_module._session_factory`` is patched to the same
       savepoint-bound factory — MCP tools and any code path that uses
       ``session_scope()`` directly also lands on the test connection.

    Without (2), MCP tools would silently bypass the per-test
    transaction and either fail to find test data or leak writes
    across tests.
    """
    from app import deps
    from app.data import database as db_module
    from app.main import create_app

    async def _override_session() -> AsyncIterator[AsyncSession]:
        factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=db_connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        async with factory() as s:
            try:
                yield s
                await s.commit()  # savepoint commit; outer rollback wins.
            except Exception:
                await s.rollback()
                raise

    # Patch + remember originals. The patched factory binds every MCP
    # tool session to the same connection the HTTP routes use.
    original_factory = db_module._session_factory
    original_engine = db_module._engine
    db_module._session_factory = async_sessionmaker(
        bind=db_connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )

    app = create_app()
    app.dependency_overrides[deps._session_dep] = _override_session

    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            yield c
    finally:
        # Restore module state. If two test sessions ran in the same
        # process (e.g., re-runs), the second one would see the
        # patched factory otherwise.
        db_module._session_factory = original_factory
        db_module._engine = original_engine


@pytest.fixture
def auth_payload() -> dict[str, str]:
    """Default test user credentials. Override in a specific test if you
    need a different identity."""
    return {"email": "tester@example.com", "password": "supersecret"}


@pytest_asyncio.fixture
async def authed_client(client: AsyncClient, auth_payload: dict[str, Any]) -> AsyncClient:
    """An ``AsyncClient`` pre-loaded with a bearer token.

    Registers the default user (or whatever ``auth_payload`` overrides
    to) and sets ``Authorization: Bearer ...`` on the client so every
    subsequent request is authenticated.
    """
    resp = await client.post("/auth/register", json=auth_payload)
    assert resp.status_code == 201, resp.text
    access = resp.json()["access"]
    client.headers["authorization"] = f"Bearer {access}"
    return client


# ---------------------------------------------------------------------------
# SSE-specific test infrastructure.
#
# The default ``client`` fixture wraps every write in an outer transaction
# that is rolled back on teardown. That's load-bearing for isolation, but
# it means writes never actually commit — and Postgres' ``NOTIFY`` only
# fires at commit. So SSE tests (which exercise LISTEN/NOTIFY end-to-end)
# need a session that really commits.
#
# Additionally, httpx's ``ASGITransport`` buffers the full response body
# before returning — incompatible with infinite SSE streams. So we spin
# up an actual ``uvicorn`` server on a random port and connect over real
# HTTP. The cost (one TCP listener per test) is worth it; SSE testing
# *needs* a real streaming transport to be honest.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def committed_client(database_url: str) -> AsyncIterator[AsyncClient]:
    """HTTP client whose sessions commit, talking to a real local uvicorn.

    Why this exists
    ---------------
    Two reasons SSE tests can't reuse the default ``client`` fixture:

    1. LISTEN/NOTIFY only fires at COMMIT. The default fixture's per-test
       transaction is rolled back, so subscribers would see nothing.
    2. ``ASGITransport`` accumulates the response body and only releases
       it after the ASGI app finishes — fatal for long-running SSE
       generators. A real uvicorn server streams body chunks as they're
       sent.

    Cleanup is by ``TRUNCATE`` of every table the SSE feature touches,
    rather than the outer rollback that the other fixtures rely on.

    Side effects
    ------------
    * Spins up a ``uvicorn`` server on a random localhost port for the
      duration of the test. The server runs the FastAPI lifespan, which
      starts/stops the ``EventBroker``.
    * Patches ``app.data.database._session_factory`` and ``_engine`` so
      both DI-driven and ``session_scope()``-driven code paths use the
      test DB. A *fresh* engine is built per test (with ``NullPool``) —
      sharing a session-scoped engine across tests caused poisoned
      connections after SSE cancellations.
    """
    import socket

    import uvicorn
    from sqlalchemy import text
    from sqlalchemy.pool import NullPool
    from sse_starlette.sse import AppStatus

    from app import deps
    from app.data import database as db_module
    from app.data.pubsub import reset_broker_for_tests
    from app.main import create_app

    # sse-starlette installs process-wide hooks that propagate uvicorn
    # shutdown signals into a global ``AppStatus.should_exit`` flag and a
    # poller that introspects ``signal.getsignal(SIGTERM).__self__``. Across
    # multiple uvicorn instances in the same process (one per test), this
    # state machine ends up firing shutdown for *new* servers because the
    # poller still finds a prior server's ``should_exit=True``. Disabling
    # automatic graceful drain takes both hooks out of the picture — our
    # tests don't need the production-grade SIGTERM behaviour.
    AppStatus.should_exit = False
    AppStatus.disable_automatic_graceful_drain()

    # Fresh per-test engine. NullPool: each checkout opens a new connection,
    # avoids carrying over half-cancelled connections from a prior test's
    # SSE teardown.
    test_engine = create_async_engine(database_url, future=True, poolclass=NullPool)
    real_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=test_engine,
        expire_on_commit=False,
        autoflush=False,
        autocommit=False,
    )

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with real_factory() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    original_factory = db_module._session_factory
    original_engine = db_module._engine
    db_module._session_factory = real_factory
    db_module._engine = test_engine

    # The broker singleton may carry leftover state from a previous test
    # that did not run its full teardown — reset so the lifespan starts
    # a fresh one.
    reset_broker_for_tests()

    app = create_app()
    app.dependency_overrides[deps._session_dep] = _override_session

    # Pick a free port. The bind-then-close gives us a port that's almost
    # certainly free in the next millisecond; uvicorn re-binds it.
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        loop="asyncio",
        lifespan="on",
        access_log=False,
    )
    server = uvicorn.Server(config)
    server_task = asyncio.create_task(server.serve())

    # Wait for the server to become ready. uvicorn flips ``server.started``
    # to True once the listening socket is bound and the lifespan is up.
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.025)
    else:
        server.should_exit = True
        await server_task
        raise RuntimeError("uvicorn test server failed to start in time")

    try:
        async with AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            yield c
    finally:
        server.should_exit = True
        # Give the server a moment to shut down its tasks; if it's stuck
        # on a slow SSE generator the task will be cancelled by uvicorn.
        try:
            await asyncio.wait_for(server_task, timeout=5.0)
        except TimeoutError:
            server_task.cancel()
        reset_broker_for_tests()
        db_module._session_factory = original_factory
        db_module._engine = original_engine
        # Wipe rows created during the test. Order: dependent tables first.
        # ``RESTART IDENTITY`` is irrelevant here (we don't use serial
        # columns) but ``CASCADE`` is harmless safety.
        async with test_engine.begin() as conn:
            await conn.execute(
                text(
                    "TRUNCATE TABLE event_log, item_version, item, user_account "
                    "RESTART IDENTITY CASCADE"
                )
            )
        await test_engine.dispose()


@pytest_asyncio.fixture
async def committed_authed_client(
    committed_client: AsyncClient, auth_payload: dict[str, Any]
) -> AsyncClient:
    """``committed_client`` pre-loaded with a bearer token for the default user."""
    resp = await committed_client.post("/auth/register", json=auth_payload)
    assert resp.status_code == 201, resp.text
    access = resp.json()["access"]
    committed_client.headers["authorization"] = f"Bearer {access}"
    return committed_client
