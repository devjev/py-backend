"""JWT minting + verification.

Role
----
Single source of truth for token format. Services call ``mint_access`` and
``mint_refresh`` after a successful login or refresh; the auth dep
(``deps.get_current_user``) and the MCP auth helper
(``mcp/auth.py``) call ``decode_token`` to verify inbound bearer tokens.

Token contract
--------------
* ``sub`` — UUID of the user, as string.
* ``iat`` — issued-at, unix seconds.
* ``exp`` — expiry, unix seconds.
* ``typ`` — ``"access"`` or ``"refresh"``. Validated at decode time so an
  access endpoint cannot accept a refresh token, and vice versa.

Decisions / tradeoffs
---------------------
* HS256 (symmetric, single secret). For a multi-service deployment, this
  is the move to revisit: RS256 with a public key would let other
  services verify without sharing the signing secret. Keep this in
  one module so the change is local.
* Two TTLs, not one. Short-lived access (15 min default) limits the
  blast radius of a leaked token; long-lived refresh (14 days default)
  keeps users logged in.
* ``typ`` claim required (not optional). Catches the "use refresh as
  access" attack class. Adding new token types (e.g., ``email_verify``)
  means extending the ``Literal``, not bypassing it.
* ``ValueError`` for every decode failure. Callers (``deps.py``,
  ``mcp/auth.py``) wrap that in ``AuthenticationError``. The error
  message is *part* of the wrapping; if you change a message here, look
  at what reaches the client.

When modifying
--------------
* Adding a claim: add it to ``_mint`` and to ``decode_token``'s expected
  shape if it's required. Tokens issued under the old shape must still
  decode (or rotate the secret).
* Secret rotation pattern: ship a deploy that decodes against
  ``[old, new]`` and mints against ``new``; ship a follow-up deploy that
  drops the old secret.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

import jwt

__all__ = ["mint_access", "mint_refresh", "decode_token", "TokenType"]

TokenType = Literal["access", "refresh"]

_ALGORITHM = "HS256"


def _mint(
    *,
    sub: UUID,
    secret: str,
    ttl_seconds: int,
    token_type: TokenType,
) -> str:
    """Internal: build a signed JWT. Use ``mint_access`` / ``mint_refresh``."""
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": str(sub),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl_seconds)).timestamp()),
        "typ": token_type,
    }
    return jwt.encode(payload, secret, algorithm=_ALGORITHM)


def mint_access(*, sub: UUID, secret: str, ttl_seconds: int) -> str:
    """Short-lived bearer for protected endpoints."""
    return _mint(sub=sub, secret=secret, ttl_seconds=ttl_seconds, token_type="access")


def mint_refresh(*, sub: UUID, secret: str, ttl_seconds: int) -> str:
    """Long-lived token, accepted only by ``POST /auth/refresh``."""
    return _mint(sub=sub, secret=secret, ttl_seconds=ttl_seconds, token_type="refresh")


def decode_token(
    token: str,
    *,
    secret: str,
    expected_type: TokenType,
) -> dict[str, Any]:
    """Verify signature, expiry, and token type.

    Returns the claims dict on success. Raises ``ValueError`` with a
    user-safe message on any failure — callers translate this into
    ``AuthenticationError``. Never raises the underlying PyJWT exceptions
    to the auth dependency; that keeps the API surface stable.
    """
    try:
        claims = jwt.decode(token, secret, algorithms=[_ALGORITHM])
    except jwt.ExpiredSignatureError as e:
        raise ValueError("Token expired.") from e
    except jwt.InvalidTokenError as e:
        raise ValueError("Invalid token.") from e
    if claims.get("typ") != expected_type:
        raise ValueError("Wrong token type.")
    return claims
