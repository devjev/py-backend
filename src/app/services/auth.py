"""Authentication service: register, login, refresh.

Role
----
The business logic for everything ``/auth/*`` does. Both the FastAPI
router (``app/api/auth.py``) and any future MCP auth tool call into here.
This module has zero HTTP knowledge — it takes typed inputs, returns
typed outputs, and raises ``AppError`` subclasses on failure.

Decisions / tradeoffs
---------------------
* Plain async functions, not a service class. CLAUDE.md §3 rule #1 +
  the design discussion in the original plan: no shared state across
  calls, all dependencies pass through arguments. A class would be
  ceremony.
* The session is passed in, not built here. That's what lets tests share
  the savepoint connection across the test client and direct service
  calls.
* ``Settings`` is also passed in (not pulled from ``get_settings()``)
  because the service then stays free of the FastAPI dependency-injection
  import. Routers and MCP tools fetch settings themselves and forward.
* ``authenticate_user`` returns a generic "Invalid credentials" on every
  failure (wrong email, wrong password, inactive user). This is the
  standard "no enumeration" rule — a bad-actor probing for valid emails
  can't tell apart the modes.
* ``refresh_tokens`` re-loads the user from the DB on every refresh.
  This catches deactivation between issue and refresh; the cost is one
  ``SELECT`` per refresh, which is negligible.
* Tokens are issued in pairs (access + refresh) by both register and
  login. The router decides whether to return both.

When modifying
--------------
* If you add account lockout, rate limiting, or 2FA, this is where the
  business logic lives. Don't put it in the router.
* If you change ``RegisterPayload`` / ``LoginPayload``, the router's
  request body schemas update automatically because they pass the
  service payload type straight through.
* Be careful not to leak the ``User`` instance's ``password_hash`` field
  through any public response. The ``TokenResponse`` schema in the
  router controls what reaches the wire — keep it that way.
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from app.config import Settings
from app.data.model import User
from app.errors import AuthenticationError, ConflictError
from app.security.jwt import decode_token, mint_access, mint_refresh
from app.security.passwords import hash_password, verify_password

__all__ = [
    "RegisterPayload",
    "LoginPayload",
    "TokenPair",
    "register_user",
    "authenticate_user",
    "refresh_tokens",
]


class RegisterPayload(BaseModel):
    """Inbound registration payload. ``min_length=8`` on the password is the
    floor — services upstream may also rate-limit registrations."""

    email: EmailStr
    password: str = Field(min_length=8, max_length=200)


class LoginPayload(BaseModel):
    """Inbound login payload. Deliberately no min_length on password here:
    we want to allow long-deprecated weak passwords to still log in (and
    then be prompted to rotate)."""

    email: EmailStr
    password: str


@dataclass(frozen=True)
class TokenPair:
    """A freshly-minted access+refresh pair. Frozen so callers can't mutate
    it accidentally before serialising."""

    access: str
    refresh: str


def _issue_tokens(user: User, settings: Settings) -> TokenPair:
    """Build a TokenPair for ``user`` from current settings. Internal."""
    secret = settings.jwt_secret.get_secret_value()
    return TokenPair(
        access=mint_access(
            sub=user.entity_id, secret=secret, ttl_seconds=settings.jwt_access_ttl_seconds
        ),
        refresh=mint_refresh(
            sub=user.entity_id, secret=secret, ttl_seconds=settings.jwt_refresh_ttl_seconds
        ),
    )


async def register_user(
    session: AsyncSession,
    *,
    payload: RegisterPayload,
    settings: Settings,
) -> tuple[User, TokenPair]:
    """Create a new user and return them with a fresh token pair.

    Raises ``ConflictError`` (409) if the email is already taken. Email
    uniqueness is also enforced by the DB unique index — this check is
    here so we get a clean error envelope instead of an IntegrityError.
    """
    existing = (
        await session.execute(select(User).where(User.email == payload.email))
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError("A user with that email already exists.")

    user = User(
        email=payload.email,
        password_hash=hash_password(payload.password),
        is_active=True,
    )
    session.add(user)
    await session.flush()
    return user, _issue_tokens(user, settings)


async def authenticate_user(
    session: AsyncSession,
    *,
    payload: LoginPayload,
    settings: Settings,
) -> tuple[User, TokenPair]:
    """Verify password and issue tokens. ``AuthenticationError`` on any
    failure — see module docstring for the no-enumeration policy."""
    user = (
        await session.execute(select(User).where(User.email == payload.email))
    ).scalar_one_or_none()
    if (
        user is None
        or not user.is_active
        or not verify_password(payload.password, user.password_hash)
    ):
        # Generic message — no enumeration.
        raise AuthenticationError("Invalid credentials.")
    return user, _issue_tokens(user, settings)


async def refresh_tokens(
    session: AsyncSession,
    *,
    refresh_token: str,
    settings: Settings,
) -> TokenPair:
    """Exchange a refresh token for a fresh access+refresh pair.

    Re-loads the user from the DB so a user deactivated between issue
    and refresh is rejected on the next refresh attempt.
    """
    try:
        claims = decode_token(
            refresh_token,
            secret=settings.jwt_secret.get_secret_value(),
            expected_type="refresh",
        )
    except ValueError as e:
        raise AuthenticationError(str(e)) from e

    from uuid import UUID

    try:
        user_id = UUID(claims["sub"])
    except (KeyError, ValueError) as e:
        raise AuthenticationError("Malformed token subject.") from e

    user = (
        await session.execute(select(User).where(User.entity_id == user_id))
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        raise AuthenticationError("User no longer valid.")
    return _issue_tokens(user, settings)
