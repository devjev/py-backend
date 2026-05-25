"""Data layer.

Subpackages:
* ``database`` — async engine + session helpers (the only DB door).
* ``base``     — ``BaseEntity`` mixin every model inherits.
* ``ids``      — UUIDv7 + opaque cursor encode/decode.
* ``meta``     — ``@versioned`` decorator + change-context machinery.
* ``model``    — concrete table-mapped classes. Importing this package
  is what populates ``SQLModel.metadata`` for schema tools.

Nothing outside this package should import ``sqlalchemy`` directly —
keep all ORM-shaped knowledge on this side of the wall.
"""
