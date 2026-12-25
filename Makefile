# The commit the complexity, contract-version and sprawl gates compare with is the merge base of HEAD and this. Never
# this branch's own name: a branch compared with itself has changed nothing, so the gates pass whatever it holds.
BASE ?= origin/main

# The code gates shared by jtouley's repositories, from jtouley/covenant at one commit. They only read the code, so
# they run in an environment of their own; this package's DuckDB and dbt are not theirs.
COVENANT_COMMIT := 0927c323f8ffe036311d1ebe2c6cafd67a25bacb
COVENANT = COVENANT_BASE=$(BASE) uvx -q --python 3.13 \
	--from "odcs-covenant[dev] @ git+https://github.com/jtouley/covenant@$(COVENANT_COMMIT)" covenant lint
SPRAWL := lock sprawl copies workflows openssf

# The lowest share of both packages the whole suite may cover, branches included. It was 94% on 25 December 2026.
COV_FLOOR ?= 90

.PHONY: check install lint dead-fixtures test coverage complexity contract-versions sprawl sprawl-update sprawl-accept-new
# Everything CI runs on a pull request, but for the audits that need the network (.github/workflows).
check: install lint dead-fixtures test coverage

install:
	uv sync --locked --no-editable

lint:
	uv run --no-sync ruff check .
	uv run --no-sync ruff format --check .
	COMPLEXITY_BASE=$(BASE) UV_NO_SYNC=1 uv run --no-sync pre-commit run --all-files --show-diff-on-failure
	uv run --no-sync quantflux-contract-versions --base $(BASE) --root .
	$(COVENANT) $(SPRAWL)

# Every test, or the files named in TESTS. CI gives each of its jobs a share.
TESTS ?= tests
test:
	uv run --no-sync pytest -n auto --dist loadfile --cov --cov-report= $(TESTS)

# Every fixture is used by some test. It collects the whole suite and runs none of it.
dead-fixtures:
	uv run --no-sync pytest --dead-fixtures -q

# What the last run of the whole suite covered: every branch of the gate, and the floor for the rest.
coverage:
	uv run --no-sync coverage report --include='*/quantflux_exec/gate.py' --show-missing --fail-under=100
	uv run --no-sync coverage report --skip-covered --fail-under=$(COV_FLOOR)

# One gate alone, each also part of check. BASE names another base branch or commit.
complexity:
	COMPLEXITY_BASE=$(BASE) UV_NO_EDITABLE=1 uv run --frozen pre-commit run complexipy --all-files

# Every contract changed since the merge base with BASE carries the version bump its change class needs
# (contracts/_change_classes.yaml); a deleted or renamed contract, or a stale data product port, fails too.
contract-versions:
	UV_NO_EDITABLE=1 uv run --frozen quantflux-contract-versions --base $(BASE) --root .

# No new dead code, test importing another test, fixture copied between files or copied block. What was there on
# 25 December 2026 is in .sprawl-baseline.json and .jscpd-baseline.json, which only shrink.
sprawl:
	$(COVENANT) $(SPRAWL)

# After fixing one: take it off the lists. It never adds one.
sprawl-update:
	$(COVENANT) --fix $(SPRAWL)

# Puts today's findings on the lists and prints each. Say why in the pull request.
sprawl-accept-new:
	$(COVENANT) --accept-new $(SPRAWL)
