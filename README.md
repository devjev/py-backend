# pg-py-backend

A reference FastAPI + FastMCP backend in Python 3.12+. Built as a guide for
AI coding agents (Claude Code, Cursor, …) and humans on what a "good"
Python backend looks like in this codebase family.

**Read [CLAUDE.md](./CLAUDE.md) first** — it's the source of truth for
architecture, conventions, and how to add new resources.

## Quickstart

```bash
docker compose up -d db
cp .env.example .env
uv sync
uv run python scripts/create_schema.py   # dev/test only — see CLAUDE.md §12
uv run uvicorn app.main:app --reload
```

REST API at `http://localhost:8000`, OpenAPI docs at `/docs`, MCP server
mounted at `/mcp`.

For local stdio MCP (Claude Desktop, Cursor):

```bash
MCP_BEARER_TOKEN=<your-access-token> uv run python -m app.mcp_server
```

## Common commands

| | |
|---|---|
| `make db` | start Postgres via docker compose |
| `make run` | start the HTTP server |
| `make mcp` | start the stdio MCP server |
| `make test` | run pytest |
| `make check` | lint + typecheck + test |

## Migrations

This reference deliberately does **not** ship a migration tool. Choose one
that fits your project — Alembic, dbmate, atlas, sqitch, hand-written SQL.
See CLAUDE.md §12 for the rationale and a checklist of what your choice
needs to satisfy.
