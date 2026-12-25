# The commit both gates below compare with is the merge base of HEAD and this. Never a branch's own name: a branch
# compared with itself has changed nothing, so both gates pass whatever it holds.
BASE ?= origin/main

.PHONY: check complexity contract-versions
check:
	uv sync --locked --no-editable
	uv run --no-sync ruff check .
	uv run --no-sync ruff format --check .
	COMPLEXITY_BASE=$(BASE) UV_NO_SYNC=1 uv run --no-sync pre-commit run --all-files
	uv run --no-sync quantflux-contract-versions --base $(BASE) --root .
	uv run --no-sync pytest -n auto --dist loadfile --cov=quantflux_exec.gate --cov-branch --cov-fail-under=100 --cov-report=term-missing:skip-covered

# The complexity gate alone (also part of check). BASE names another base branch or commit.
complexity:
	COMPLEXITY_BASE=$(BASE) UV_NO_EDITABLE=1 uv run --frozen pre-commit run complexipy --all-files

# The contract-version check alone (also part of check): every contract changed since the merge base with BASE carries
# the version bump its change class needs (contracts/_change_classes.yaml); a deleted or renamed contract, or a stale
# data product port, fails too.
contract-versions:
	UV_NO_EDITABLE=1 uv run --frozen quantflux-contract-versions --base $(BASE) --root .
