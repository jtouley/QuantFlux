# The complexity gate's base: the code lives on this branch, not yet on main (which holds only the first commit), so
# comparing with main would count every function as new. Delete this line once the branch reaches main.
COMPLEXITY_BASE ?= origin/ccr-a27fcafa-fzcbjf

.PHONY: check complexity
check:
	uv sync --locked --no-editable
	uv run --no-sync ruff check .
	uv run --no-sync ruff format --check .
	COMPLEXITY_BASE=$(COMPLEXITY_BASE) UV_NO_SYNC=1 uv run --no-sync pre-commit run complexipy --all-files
	uv run --no-sync pytest --cov=quantflux_exec.gate --cov-branch --cov-fail-under=100 --cov-report=term-missing:skip-covered

# The complexity gate alone (also part of check). COMPLEXITY_BASE names another base branch or commit.
complexity:
	COMPLEXITY_BASE=$(COMPLEXITY_BASE) UV_NO_EDITABLE=1 uv run --frozen pre-commit run complexipy --all-files
