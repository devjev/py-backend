"""Authenticated user account.

Role
----
The principal of every authenticated request. ``services/auth.py`` creates
and authenticates these; ``deps.get_current_user`` resolves a User from a
JWT and binds its id into the audit context.

Decisions / tradeoffs
---------------------
* Table name ``user_account``. ``user`` is a reserved word in Postgres and
  some other databases; avoiding it saves quoting noise in raw SQL forever.
* **Not @versioned**. This is identity data, not user-mutable business
  data. Audit lives in adjacent log tables (failed-login attempts, password
  resets) when you need it, not in row-history. CLAUDE.md §4 rule #5.
* ``password_hash`` is the argon2id hash string from ``security/passwords.py``
  — never the plaintext. Reads of this column should never leave the service
  layer; ``UserRead``-style schemas omit it.
* ``is_active`` (not ``deleted_at``). Disabling a user is an auth concern,
  not a soft-delete; the row stays referenced by every audit entry. Real
  deletion would orphan history. If you eventually need GDPR erasure,
  add a separate ``erased_at`` column and zero out PII fields explicitly.

When modifying
--------------
* If you add fields like ``display_name`` or ``email_verified_at``, they
  belong here. If you'd be tempted to add ``preferences: dict`` — read
  CLAUDE.md §4 rule #6 first; default to a separate ``user_preference``
  table or a typed columns set, not JSONB.
* Email is currently the login handle and is unique. If you split login
  from contact email, add a separate ``login_handle`` column and migrate;
  don't reuse ``email`` for both.
"""

from __future__ import annotations

from sqlmodel import Field

from app.data.base import BaseEntity

__all__ = ["User"]


class User(BaseEntity, table=True):
    __tablename__ = "user_account"  # type: ignore[assignment]  # avoid reserved word `user`

    email: str = Field(index=True, unique=True, max_length=255)
    password_hash: str = Field(max_length=255)
    is_active: bool = Field(default=True)
