.PHONY: check
check:
	uv sync --locked --no-editable
	uv run --no-sync ruff check .
	uv run --no-sync ruff format --check .
	uv run --no-sync pytest
