"""UUIDv7 generation and opaque cursor encoding.

Role
----
Single source of truth for primary-key generation across the codebase, and for
the cursor encoding used by every paginated list endpoint. Both concerns live
together because both rest on the same property: UUIDv7 ids are time-sortable.

Decisions / tradeoffs
---------------------
* UUIDv7 over UUID4. v7 ids embed a millisecond timestamp in the high bits,
  so they sort chronologically. That gives us free cursor pagination
  (``WHERE entity_id > :cursor ORDER BY entity_id``) and naturally-clustered
  inserts on btree primary keys. v4 ids are uniformly random — pagination
  needs OFFSET or a separate sort column, and inserts thrash the btree.
* Cursors are *opaque* base64-encoded JSON. Callers MUST NOT parse them. We
  pay a tiny size overhead so we can change the cursor shape later
  (e.g., to a (created_at, id) tuple) without breaking any client.
* JSON envelope inside the base64 leaves room for future fields without
  changing the cursor surface.

When modifying
--------------
* Don't expose ``uuid6.uuid7`` directly to callers — import ``new_id`` from
  here. Keeps the choice swappable in one place.
* If the cursor shape changes, the encode/decode pair must stay symmetric
  and any older cursor format must still decode (or be rejected with a
  clear error) for at least one deploy cycle.
* ``decode_cursor`` raises ``ValueError`` on garbage. Callers (the items
  service) catch this and translate to ``ValidationError``; preserve that.
"""

from __future__ import annotations

import base64
import json
from uuid import UUID

from uuid6 import uuid7 as _uuid7

__all__ = ["new_id", "encode_cursor", "decode_cursor"]


def new_id() -> UUID:
    """Generate a fresh UUIDv7. Use this for every primary key in the codebase."""
    return _uuid7()


def encode_cursor(after: UUID) -> str:
    """Encode a UUID as an opaque base64url cursor.

    The cursor is intentionally opaque: callers MUST NOT parse it. We can
    change the shape later (e.g., to a tuple) without breaking clients.
    """
    payload = json.dumps({"after": str(after)}).encode()
    return base64.urlsafe_b64encode(payload).rstrip(b"=").decode()


def decode_cursor(cursor: str) -> UUID:
    """Decode an opaque cursor back to a UUID. Raises ``ValueError`` on garbage.

    The items service converts this ValueError into a 422 ``ValidationError``
    so clients see a stable error envelope. Keep the exception type.
    """
    padded = cursor + "=" * (-len(cursor) % 4)
    raw = base64.urlsafe_b64decode(padded.encode())
    data = json.loads(raw)
    if not isinstance(data, dict) or "after" not in data:
        raise ValueError("invalid cursor")
    return UUID(data["after"])
