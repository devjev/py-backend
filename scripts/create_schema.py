"""Dev/test helper: create all tables from SQLModel metadata.

Role
----
A stand-in for a real migration tool. The reference repo deliberately
doesn't ship one — pick what fits your project (Alembic, dbmate, atlas,
sqitch, plain SQL files; see CLAUDE.md §13).

Use this script to:
* Bring a fresh dev DB up in one command.
* Reset a dev DB to a known state after experimentation.

**Never use this in production.** It cannot evolve schemas, only create
them. As soon as two engineers make parallel schema changes, you need
a real migration history.

How it works
------------
Importing ``app.data.model`` registers every table on
``SQLModel.metadata`` as a side effect. ``create_all`` then issues
``CREATE TABLE IF NOT EXISTS`` statements for everything registered.

When modifying
--------------
* Don't add data-seeding here. Schema scripts and seed scripts should
  be separate concerns.
* If you swap in a real migration tool, delete this file and update
  the README + CLAUDE.md quickstart to call the new tool.
"""

from __future__ import annotations

import asyncio

from sqlmodel import SQLModel

from app.data import model as _model  # noqa: F401  # pyright: ignore[reportUnusedImport]
from app.data.database import build_engine


async def _main() -> None:
    engine = build_engine()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        print("created", sorted(SQLModel.metadata.tables.keys()))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_main())
