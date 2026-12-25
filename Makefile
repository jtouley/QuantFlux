# What a change is compared with: the merge base of HEAD and this branch or commit.
BASE ?= origin/main
export COVENANT_BASE ?= $(BASE)

.PHONY: check lint test contract-versions
check: lint test

# Every commit hook on every file. `covenant lint` among them holds the gates every repository on covenant passes:
# complexity, types, sprawl, copies, workflows, the boundary with covenant, contracts and their versions.
lint:
	uv sync --locked
	uv run --no-sync pre-commit run --all-files

test:
	uv sync --locked
	uv run --no-sync pytest -n auto --dist loadfile --cov=quantflux_exec.gate --cov-branch --cov-fail-under=100 --cov-report=term-missing:skip-covered

# The contract-version check alone (also part of lint): every contract changed since the merge base with BASE carries
# the version bump its change class needs (covenant's change_classes.yaml); a deleted or renamed contract, or a stale
# data product port, fails too.
contract-versions:
	uv run --frozen quantflux-contract-versions --base $(BASE) --root .
