"""FastAPI dependencies: settings, DB session, current user.

Role
----
The bridge between FastAPI's DI system and the rest of the codebase.
Routers consume these via ``Annotated[..., Depends(...)]`` aliases
(``SessionDep``, ``SettingsDep``, ``CurrentUserDep``); nothing in
``app.api`` should import from ``app.data`` or ``app.security`` directly.

The auth dependency does triple duty
-------------------------------------
``get_current_user`` is the single place where:

1. The bearer token is validated and decoded.
2. The user is loaded from the DB.
3. The actor is bound to ``actor_id_var`` (so every subsequent log record
   carries it) and to the audit change-context (so every ``@versioned``
   mutation in this request stamps ``actor_id``).

Doing all three here means routers never have to remember to set the
change context — that's CLAUDE.md rule #7 in action.

Decisions / tradeoffs
---------------------
* No FastAPI ``Security`` / ``OAuth2PasswordBearer`` — we accept the
  bearer header directly. That keeps the auth dep transport-agnostic;
  the MCP path uses a parallel helper (``app/mcp/auth.py``) that reaches
  the same point through a different header source.
* 401 (not 403) for any failure — missing, malformed, expired,
  unknown-user. We don't enumerate why; the client just sees
  "unauthenticated, get a new token."
* The session dep wraps ``app.data.database.get_session`` so tests can
  override *this* function (via ``app.dependency_overrides``) instead of
  monkey-patching the module-level helper. ``tests/conftest.py`` does
  exactly that.

When modifying
--------------
* If you add a dep that needs the current user, accept ``CurrentUserDep``
  rather than re-implementing the JWT decode. That keeps actor binding
  centralised and consistent.
* If you change the JWT claim layout (``sub`` shape, new required
  claims), update both this module and ``app/mcp/auth.py`` to match —
  they share the contract.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Annotated

from fastapi import Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from app.config import Settings, get_settings
from app.data.database import get_session as _get_session
from app.data.meta import set_change_context
from app.data.model import User
from app.errors import AuthenticationError
from app.logging import actor_id_var
from app.security.jwt import decode_token

__all__ = [
    "SessionDep",
    "SettingsDep",
    "CurrentUserDep",
    "get_current_user",
]


async def _session_dep() -> AsyncGenerator[AsyncSession, None]:
    """Thin re-export of ``database.get_session`` as a FastAPI dependency.

    Existing as its own symbol so tests can target it for override without
    touching the module-level engine state.
    """
    async for s in _get_session():
        yield s


# Type aliases — keep router signatures short and consistent.
SessionDep = Annotated[AsyncSession, Depends(_session_dep)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


async def get_current_user(
    session: SessionDep,
    settings: SettingsDep,
    authorization: Annotated[str | None, Header()] = None,
) -> User:
    """Resolve the principal from ``Authorization: Bearer <jwt>``.

    On success, binds the actor to:
    * ``actor_id_var`` — picked up by every structlog record.
    * the audit ``ChangeContext`` — stamped onto every ``@versioned`` write.

    On failure, raises ``AuthenticationError`` (401). All failure modes
    return the same status code on purpose — no enumeration.
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise AuthenticationError("Missing bearer token.")
    token = authorization.split(" ", 1)[1].strip()
    try:
        claims = decode_token(
            token, secret=settings.jwt_secret.get_secret_value(), expected_type="access"
        )
    except ValueError as e:
        raise AuthenticationError(str(e)) from e

    try:
        from uuid import UUID

        user_id = UUID(claims["sub"])
    except (KeyError, ValueError) as e:
        raise AuthenticationError("Malformed token subject.") from e

    user = (
        await session.execute(select(User).where(User.entity_id == user_id))
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        raise AuthenticationError("User no longer valid.")

    # Bind once for the rest of the request. Anything that runs after this
    # — service writes, log lines, audit rows — will carry the actor.
    actor_id_var.set(str(user.entity_id))
    set_change_context(actor_id=user.entity_id)
    return user


CurrentUserDep = Annotated[User, Depends(get_current_user)]
