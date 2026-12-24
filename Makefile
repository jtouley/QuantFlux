# The complexity gate's base: the code lives on this branch, not yet on main (which holds only the first commit), so
# comparing with main would count every function as new. Delete this line once the branch reaches main.
COMPLEXITY_BASE ?= origin/ccr-a27fcafa-fzcbjf

.PHONY: check complexity contract-versions
check:
	uv sync --locked --no-editable
	uv run --no-sync ruff check .
	uv run --no-sync ruff format --check .
	COMPLEXITY_BASE=$(COMPLEXITY_BASE) UV_NO_SYNC=1 uv run --no-sync pre-commit run --all-files
	uv run --no-sync quantflux-contract-versions --base $(BASE) --root .
	uv run --no-sync pytest -n auto --dist loadfile --cov=quantflux_exec.gate --cov-branch --cov-fail-under=100 --cov-report=term-missing:skip-covered

# The complexity gate alone (also part of check). COMPLEXITY_BASE names another base branch or commit.
complexity:
	COMPLEXITY_BASE=$(COMPLEXITY_BASE) UV_NO_EDITABLE=1 uv run --frozen pre-commit run complexipy --all-files

# The contract-version check alone (also part of check): every contract changed since the merge base with BASE carries
# the version bump its change class needs (contracts/_change_classes.yaml); a deleted or renamed contract, or a stale
# data product port, fails too.
BASE ?= $(COMPLEXITY_BASE)
contract-versions:
	UV_NO_EDITABLE=1 uv run --frozen quantflux-contract-versions --base $(BASE) --root .
