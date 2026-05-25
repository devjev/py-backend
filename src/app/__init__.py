"""``app`` — the reference FastAPI + FastMCP backend.

See ``CLAUDE.md`` at the repo root for architecture, conventions, and
the rationale behind every load-bearing decision.

This file intentionally re-exports nothing. Each layer
(``app.api``, ``app.mcp``, ``app.services``, ``app.data``, ``app.security``)
is imported from its own namespace; top-level wildcard imports would
pull in heavy modules at process start.
"""

__version__ = "0.1.0"
