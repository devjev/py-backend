"""Service layer — the single home for business logic.

Each module here exposes plain async functions that take a session and
typed inputs, do work, and return ORM objects or typed results. Both
the REST routers (``app.api``) and the MCP tools (``app.mcp``) call
into here. **Routers and tools never contain business logic.** That's
CLAUDE.md §3 rule #1.

Adding a new resource: create ``app/services/<name>.py``, then a
matching adapter under ``app/api/<name>.py`` and (if needed)
``app/mcp/<name>.py`` that wraps these calls.
"""
