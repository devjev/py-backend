"""Password hashing.

Role
----
The only module in the codebase that knows how passwords become bytes.
Services call ``hash_password`` on register and ``verify_password`` on
login. Nothing else touches the hash format.

Decisions / tradeoffs
---------------------
* argon2id (the default mode of ``argon2-cffi``'s ``PasswordHasher``).
  OWASP-recommended; side-channel-resistant; modern. We don't use bcrypt
  because it caps password length at 72 bytes and isn't side-channel
  resistant, and we don't use plain PBKDF2 because the parameter choice
  is harder to defend.
* No custom cost parameters. The library's defaults are calibrated to
  current hardware; tuning them down for "faster tests" defeats the
  point of having a slow hash.
* ``verify_password`` swallows ``VerifyMismatchError`` and returns
  ``False``. Other argon2 exceptions (corrupt hash, unsupported variant)
  propagate — those are data-integrity problems, not authentication
  failures.

When modifying
--------------
* If you upgrade the parameters, do it in this module and add a
  migration story for existing rows. ``PasswordHasher.check_needs_rehash``
  is the helper for that.
* Don't expose the underlying ``PasswordHasher`` — keep the module's
  public surface to the two free functions so callers can't accidentally
  bypass the default policy.
"""

from __future__ import annotations

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

__all__ = ["hash_password", "verify_password"]

# Module-level so we don't pay parameter-setup cost per call. Thread-safe.
_hasher = PasswordHasher()


def hash_password(plaintext: str) -> str:
    """Produce an argon2id hash string suitable for storing in ``User.password_hash``."""
    return _hasher.hash(plaintext)


def verify_password(plaintext: str, hashed: str) -> bool:
    """Constant-time verification. Returns False on mismatch; raises on
    structurally-invalid hashes (which means stored data is corrupt)."""
    try:
        return _hasher.verify(hashed, plaintext)
    except VerifyMismatchError:
        return False
