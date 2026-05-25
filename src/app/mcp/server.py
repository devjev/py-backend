"""FastMCP server composition.

Role
----
Builds the single ``FastMCP`` instance used by:

* ``app/main.py`` — mounts the HTTP transport under ``/mcp``.
* ``app/mcp_server.py`` — runs the stdio transport for local
  Claude Desktop / Cursor.

One server instance, two transports — that's the deployment story.

When adding new tool families
-----------------------------
1. Create ``app/mcp/<resource>.py`` with a ``register_<resource>_tools(mcp)``
   function (see ``items.py`` for the shape).
2. Call it here from ``build_mcp_server``.

Don't instantiate ``FastMCP`` anywhere else — tests included. Tests use
``build_mcp_server()`` directly so they exercise the same composition the
deployed app does.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from app.mcp.items import register_item_tools

__all__ = ["build_mcp_server"]


def build_mcp_server() -> FastMCP[Any]:
    """Construct the FastMCP server with all tool families registered.

    The ``instructions`` string is what coding-agent clients show users
    when they pick this server — keep it accurate. The
    ``MCP_BEARER_TOKEN`` mention is part of the auth contract; if you
    rename the env var in ``mcp/auth.py``, update this too.
    """
    mcp: FastMCP[Any] = FastMCP(
        name="pg-py-backend",
        instructions=(
            "Reference FastAPI + FastMCP backend. Tools require a bearer token: "
            "either the Authorization header (HTTP transport) or the "
            "MCP_BEARER_TOKEN env var (stdio transport)."
        ),
    )
    register_item_tools(mcp)
    return mcp
