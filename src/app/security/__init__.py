"""Security primitives.

Two modules, kept narrow on purpose:
* ``jwt``       — token mint + verify (HS256, access/refresh).
* ``passwords`` — argon2id hash + verify.

Services consume these; nothing else should. If you add a new
cryptographic primitive (signing, encryption-at-rest helpers), it
belongs here.
"""
