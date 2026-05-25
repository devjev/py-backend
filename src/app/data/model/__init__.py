"""Model re-exports — populates ``SQLModel.metadata`` as a side effect.

Role
----
Importing this package registers every table with ``SQLModel.metadata``.
That registry is what any migration tool (Alembic autogenerate, atlas,
etc.) inspects to compute diffs, and what ``scripts/create_schema.py`` and
``tests/conftest.py`` pass to ``create_all``. If a model isn't imported
here, it doesn't exist as far as schema tooling is concerned.

When adding a model
-------------------
1. Create ``app/data/model/<name>.py`` (one model per file — CLAUDE.md §3
   rule #3).
2. Add ``from .<name> import <Name>`` here and to ``__all__``.
3. ``@versioned`` models register their companion ``<name>_version``
   table as a side effect of decoration — no extra import needed.
"""

from .event_log import EventLog
from .item import Item
from .user import User

__all__ = ["EventLog", "Item", "User"]
