"""Async DB engine, session factory, and the two ways to obtain a session.

Role
----
This module owns the Postgres connection. Everything that talks to the
database — FastAPI routes via dependencies, MCP tools via ``session_scope``,
tests via patched factory — goes through one of the helpers here.

Decisions / tradeoffs
---------------------
* Async-only. ``asyncpg`` driver, ``AsyncSession``, ``async_sessionmaker``.
  The whole codebase is async (CLAUDE.md rule #2) so a single process can
  serve REST + MCP without a thread pool. Sync sessions are not provided
  on purpose — adding one would tempt drift.
* ``pool_pre_ping=True`` catches stale connections (cloud Postgres,
  long-idle workers) before they raise mid-query. The cost is one extra
  round-trip per checkout, which is negligible for our request pattern.
* ``expire_on_commit=False`` so ORM instances stay usable after the
  service commits. Without this, every attribute access after commit
  would trigger a reload and tests/serializers break unexpectedly.
* ``autoflush=False`` so services control when SQL hits the DB
  (``await session.flush()``). Implicit flushes during reads make audit
  ordering and exception sites harder to reason about.
* Two ways to get a session:
  - ``get_session`` is an async generator — the FastAPI dependency form.
  - ``session_scope`` is an async context manager — for code outside the
    FastAPI DI boundary, primarily MCP tools.
  Same commit-on-success / rollback-on-error contract in both.
  The duplication is intentional: MCP tools were originally written using
  ``async for session in get_session()``, which silently *skips* the
  post-yield ``commit`` if the body returns inside the loop. ``session_scope``
  removes that footgun.
* Engine + factory are module-level singletons built lazily on first use.
  Tests rebuild them via ``reset_engine_for_tests`` (and ``conftest`` also
  monkey-patches ``_session_factory`` directly to bind sessions to the
  savepoint-isolated connection — see ``tests/conftest.py``).

When modifying
--------------
* If you change connection options, update both the production engine
  builder (``build_engine``) and the test engine in ``tests/conftest.py``.
* Do NOT add a sync alternative. If you genuinely need sync access (a
  Celery worker that can't go async), open a separate engine in that
  module — don't extend this one.
* ``get_session`` and ``session_scope`` both commit on success. If you
  add a new caller path, mirror that contract — partial commits surprise
  the audit subsystem.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings

__all__ = [
    "build_engine",
    "build_session_factory",
    "get_session",
    "session_scope",
]


def build_engine() -> AsyncEngine:
    """Construct a fresh async engine from current settings.

    Called once at import-time via the module-level singleton helpers.
    Tests call this directly when they want their own engine bound to a
    different DATABASE_URL.
    """
    settings = get_settings()
    return create_async_engine(
        str(settings.database_url),
        echo=False,
        pool_pre_ping=True,
        future=True,
    )


def build_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Construct an async_sessionmaker bound to ``engine`` with the project's
    session conventions: no expire-on-commit, no autoflush, manual commits."""
    return async_sessionmaker(
        engine,
        expire_on_commit=False,
        autoflush=False,
        autocommit=False,
    )


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def _get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Lazily initialise the module-level engine + factory on first call.

    Tests monkey-patch ``_session_factory`` directly before this runs to
    bind sessions to the per-test savepoint connection.
    """
    global _engine, _session_factory
    if _session_factory is None:
        _engine = build_engine()
        _session_factory = build_session_factory(_engine)
    return _session_factory


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency. One session per request; commit on success,
    rollback on error.

    Use this only via ``Depends(...)`` — the generator protocol is what
    FastAPI's DI system understands. For non-FastAPI code paths (MCP tool
    bodies, scripts), use :func:`session_scope` instead.
    """
    factory = _get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Standalone async context manager equivalent to ``get_session``.

    Use this in code that isn't behind a FastAPI dependency injection
    boundary — most notably, MCP tool bodies. Same commit-on-success,
    rollback-on-error contract. Prefer this over ``async for s in
    get_session()`` in tool code: a ``return`` inside that loop will
    *skip* the post-yield commit, which is a real source of "writes
    silently disappear" bugs.
    """
    factory = _get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


def reset_engine_for_tests() -> None:
    """Tests use their own engine bound to a per-test transaction. Call this
    if you need to wipe the module-level state between test sessions.

    The standard test setup in ``tests/conftest.py`` doesn't call this —
    it monkey-patches ``_session_factory`` directly because that's enough
    to redirect both REST handlers and MCP tools onto the test connection.
    """
    global _engine, _session_factory
    _engine = None
    _session_factory = None
