"""Stdio FastMCP entrypoint.

Role
----
The minimal harness around ``build_mcp_server()`` for the stdio
transport. Run as ``uv run python -m app.mcp_server`` or
``MCP_BEARER_TOKEN=… uv run python -m app.mcp_server`` for local
Claude Desktop / Cursor / similar clients.

When to use this vs the HTTP transport
--------------------------------------
* HTTP (mounted under FastAPI at ``/mcp``) is the canonical production
  deployment.
* stdio is for local coding-agent integration where the agent spawns
  the server as a child process. No network, no port, just stdin/stdout.

Both share the FastMCP instance from ``build_mcp_server`` — the tool
surface is identical.

When modifying
--------------
* Don't import from ``app.main`` here. This entrypoint should *not*
  trigger FastAPI app construction; it's an MCP-only process.
* If you need to add startup logging, do it after ``configure_logging``
  — before that, structlog isn't wired and records go through stdlib
  defaults.
"""

from __future__ import annotations

from app.config import get_settings
from app.logging import configure_logging
from app.mcp.server import build_mcp_server


def main() -> None:
    """Configure logging and run the FastMCP server on stdio.

    Blocks until the parent process closes stdin. The session-state
    contextvars (``actor_id_var``, audit ``ChangeContext``) are
    populated lazily by ``mcp/auth.py:resolve_current_user`` on each
    tool call.
    """
    configure_logging(get_settings())
    mcp = build_mcp_server()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
