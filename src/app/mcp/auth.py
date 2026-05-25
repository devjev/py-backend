"""Authenticate MCP tool calls.

Role
----
The MCP-side counterpart to ``deps.get_current_user``. Both end at the
same place: resolve a User, bind it to ``actor_id_var`` and to the audit
change-context. The difference is *where the token comes from*, and
that depends on the MCP transport.

Two transports, two token sources
---------------------------------
* HTTP transport (mounted under FastAPI at ``/mcp``): read
  ``Authorization: Bearer`` from inbound HTTP headers via
  ``fastmcp.server.dependencies.get_http_headers``. The header is
  request-scoped; FastMCP propagates it into the tool body.
* stdio transport (``python -m app.mcp_server``, dev-local): read
  ``MCP_BEARER_TOKEN`` from the environment. This is the dev/local
  convention; production MCP traffic should always use HTTP.

Decisions / tradeoffs
---------------------
* Two sources, one resolver. The transport difference is hidden inside
  ``_extract_token`` so tool bodies never need to branch on transport.
* ``get_http_headers(include={"authorization"})`` whitelists the header
  by name. FastMCP strips ``authorization`` by default (to prevent
  accidental forwarding); the explicit whitelist is required.
* Same ``AuthenticationError`` shape as the REST auth dep — the FastMCP
  framework translates that into an MCP error response at the tool
  boundary.
* Like the REST auth dep, this binds ``actor_id_var`` and calls
  ``set_change_context``. That's how ``@versioned`` mutations triggered
  by MCP tools end up with the right ``actor_id``.

When modifying
--------------
* Adding new transports (SSE, WebSocket): extend ``_extract_token`` to
  pull from whichever transport-specific source applies. Don't
  introduce per-tool auth logic.
* If you change the JWT claim layout, mirror the change in
  ``app/deps.py`` — both paths must agree on the token contract.
"""

from __future__ import annotations

import os
from uuid import UUID

from fastmcp.server.dependencies import get_http_headers
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from app.config import get_settings
from app.data.meta import set_change_context
from app.data.model import User
from app.errors import AuthenticationError
from app.logging import actor_id_var
from app.security.jwt import decode_token

__all__ = ["resolve_current_user"]


def _extract_token() -> str:
    """Return the bearer token string, or raise ``AuthenticationError``.

    Checks HTTP headers first (the canonical transport), then falls back
    to the environment variable (the stdio dev-local convention).
    """
    headers = get_http_headers(include={"authorization"})
    raw = headers.get("authorization")
    if raw and raw.lower().startswith("bearer "):
        return raw.split(" ", 1)[1].strip()
    env_token = os.environ.get("MCP_BEARER_TOKEN")
    if env_token:
        return env_token.strip()
    raise AuthenticationError("MCP tool requires an access token (header or MCP_BEARER_TOKEN).")


async def resolve_current_user(session: AsyncSession) -> User:
    """Decode the bearer token, load the User, bind the audit context.

    Tool bodies call this immediately after opening a session::

        async with session_scope() as session:
            user = await resolve_current_user(session)
            ...

    Returns the User instance. Raises ``AuthenticationError`` on any
    failure (missing/malformed/expired token, unknown/inactive user).
    """
    token = _extract_token()
    settings = get_settings()
    try:
        claims = decode_token(
            token,
            secret=settings.jwt_secret.get_secret_value(),
            expected_type="access",
        )
    except ValueError as e:
        raise AuthenticationError(str(e)) from e

    try:
        user_id = UUID(claims["sub"])
    except (KeyError, ValueError) as e:
        raise AuthenticationError("Malformed token subject.") from e

    user = (
        await session.execute(select(User).where(User.entity_id == user_id))
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        raise AuthenticationError("User no longer valid.")

    # Bind once. Subsequent ``@versioned`` mutations stamp this actor;
    # log lines emitted from the tool body carry the actor_id field.
    actor_id_var.set(str(user.entity_id))
    set_change_context(actor_id=user.entity_id)
    return user
