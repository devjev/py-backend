"""MCP adapter package.

Mirrors ``app.api`` but for the MCP tool surface. Modules here are dumb
adapters that authenticate, call the corresponding service function, and
return a JSON-serializable dict. Same service layer as the REST routes —
see ``app/mcp/server.py:build_mcp_server`` for composition.
"""
