.PHONY: help db db-stop sync run mcp test fmt lint typecheck check

help:
	@echo "Targets:"
	@echo "  db          - start postgres via docker compose (detached)"
	@echo "  db-stop     - stop postgres"
	@echo "  sync        - uv sync (install deps)"
	@echo "  run         - uvicorn app.main:app --reload"
	@echo "  mcp         - run FastMCP stdio entrypoint"
	@echo "  test        - pytest"
	@echo "  fmt         - ruff format"
	@echo "  lint        - ruff check"
	@echo "  typecheck   - pyright"
	@echo "  check       - lint + typecheck + test"

db:
	docker compose up -d db

db-stop:
	docker compose stop db

sync:
	uv sync

run:
	uv run uvicorn app.main:app --reload --port 8000

mcp:
	uv run python -m app.mcp_server

test:
	uv run pytest -q

fmt:
	uv run ruff format .

lint:
	uv run ruff check .

typecheck:
	uv run pyright

check: lint typecheck test
