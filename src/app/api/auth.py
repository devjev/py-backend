"""``/auth`` HTTP endpoints — thin adapter over ``app.services.auth``.

Role
----
Translates JSON over HTTP into the service layer's typed calls. The
service does the work; this file only:

* Defines request/response schemas (``RefreshBody``, ``TokenResponse``).
* Picks status codes (201 for register, 200 for login/refresh).
* Sets ``operation_id`` so generated SDKs and the OpenAPI doc have
  stable names (``auth_register``, ``auth_login``, ``auth_refresh``).

If you find yourself adding logic here, push it into ``services.auth``.

When modifying
--------------
* The service's payload classes (``services.auth.RegisterPayload``,
  ``LoginPayload``) are the request body types. Change them there.
* ``TokenResponse`` lives here rather than in the service because it's
  an HTTP concern — adapters decide what to expose.
"""

from __future__ import annotations

from fastapi import APIRouter, status
from pydantic import BaseModel

from app.deps import SessionDep, SettingsDep
from app.services import auth as auth_service

router = APIRouter()


class TokenResponse(BaseModel):
    """Outbound shape for token-returning endpoints. ``token_type: "bearer"``
    is included for clients that follow the OAuth2 token-response shape."""

    access: str
    refresh: str
    token_type: str = "bearer"


class RefreshBody(BaseModel):
    """POST body for the refresh endpoint. Plain JSON, not a header — keeps
    the refresh token off proxy access logs that capture ``Authorization``."""

    refresh: str


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    response_model=TokenResponse,
    operation_id="auth_register",
)
async def register(
    body: auth_service.RegisterPayload,
    session: SessionDep,
    settings: SettingsDep,
) -> TokenResponse:
    _, tokens = await auth_service.register_user(session, payload=body, settings=settings)
    return TokenResponse(access=tokens.access, refresh=tokens.refresh)


@router.post("/login", response_model=TokenResponse, operation_id="auth_login")
async def login(
    body: auth_service.LoginPayload,
    session: SessionDep,
    settings: SettingsDep,
) -> TokenResponse:
    _, tokens = await auth_service.authenticate_user(session, payload=body, settings=settings)
    return TokenResponse(access=tokens.access, refresh=tokens.refresh)


@router.post("/refresh", response_model=TokenResponse, operation_id="auth_refresh")
async def refresh(
    body: RefreshBody,
    session: SessionDep,
    settings: SettingsDep,
) -> TokenResponse:
    tokens = await auth_service.refresh_tokens(
        session, refresh_token=body.refresh, settings=settings
    )
    return TokenResponse(access=tokens.access, refresh=tokens.refresh)
