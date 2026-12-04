.PHONY: check
check:
	uv sync --locked --no-editable
	uv run --no-sync ruff check .
	uv run --no-sync ruff format --check .
	uv run --no-sync pytest --cov=quantflux_exec.gate --cov-branch --cov-fail-under=100 --cov-report=term-missing:skip-covered
