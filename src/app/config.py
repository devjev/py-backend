"""Application settings via pydantic-settings, sourced from env + ``.env``.

Role
----
Single source of truth for runtime configuration. Every module that needs a
DB URL, JWT secret, env name, or CORS origin asks this module — never reads
``os.environ`` directly. That uniformity is what lets tests override config
by setting one env var and clearing one cache.

Access patterns
---------------
* Application code: ``Depends(get_settings)`` (see ``deps.SettingsDep``).
* Code outside the FastAPI DI boundary (MCP tools, scripts): call
  ``get_settings()`` directly. The ``@lru_cache`` makes that cheap.

Decisions / tradeoffs
---------------------
* ``DATABASE_URL`` must use ``postgresql+asyncpg://``. The validator
  rejects anything else — there is no SQLite fallback. This is enforced
  here rather than at engine construction so the failure mode is "config
  error at startup," not "obscure asyncpg error on first query."
* ``JWT_SECRET`` is ``SecretStr`` so accidental logging shows ``***``.
  Always call ``.get_secret_value()`` at the boundary where you actually
  need the bytes (``security/jwt.py``).
* ``cors_origins`` accepts a comma-separated string or a list; the
  ``mode="before"`` validator splits the CSV. This is because env vars
  are strings and we want a usable shape inside the app.
* ``env_nested_delimiter="__"`` lets a future nested settings class be
  configured as ``FEATURE__FOO=bar``. Not used yet; cheap to leave on.
* ``@lru_cache(maxsize=1)``: ``get_settings`` returns the same instance
  every call within a process. Tests call ``get_settings.cache_clear()``
  after setting test env vars (see ``tests/conftest.py``).

When modifying
--------------
* Adding a new env var: add the field with a sensible default, then
  document it in ``.env.example``.
* Never default a *secret* to a real value — defaults are for dev only.
  The current ``jwt_secret`` default is intentionally an obvious
  placeholder so production deploys notice if it's not overridden.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

__all__ = ["Settings", "get_settings"]


class Settings(BaseSettings):
    """All runtime configuration. Loaded from environment variables, falling
    back to ``.env`` if present."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
        case_sensitive=False,
    )

    env: Literal["dev", "test", "prod"] = "dev"

    # Required in real environments. The default points at the docker-compose
    # ``db`` service so ``uv run uvicorn`` works out of the box. Tests set
    # ``TEST_DATABASE_URL`` and re-read this via ``get_settings.cache_clear()``.
    database_url: str = Field(
        default="postgresql+asyncpg://app:app@localhost:5432/app",
        description="postgresql+asyncpg://user:pass@host:port/db",
    )

    jwt_secret: SecretStr = Field(default=SecretStr("dev-only-insecure-change-me"))
    jwt_access_ttl_seconds: int = 900
    jwt_refresh_ttl_seconds: int = 60 * 60 * 24 * 14

    cors_origins: list[AnyHttpUrl] = Field(default_factory=list)

    @field_validator("database_url")
    @classmethod
    def _require_asyncpg(cls, v: str) -> str:
        """Fail fast at startup if someone tries a sync driver. The codebase
        is async-only (CLAUDE.md rule #2); silently accepting ``postgresql://``
        leads to obscure runtime errors."""
        if not v.startswith("postgresql+asyncpg://"):
            raise ValueError(
                "DATABASE_URL must use the postgresql+asyncpg:// driver "
                "(see CLAUDE.md — we are async-only)."
            )
        return v

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_csv(cls, v: object) -> object:
        """Accept a comma-separated string from env vars and split into a list."""
        if isinstance(v, str):
            return [o.strip() for o in v.split(",") if o.strip()]
        return v


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide singleton accessor. Cleared by tests after mutating env."""
    return Settings()
