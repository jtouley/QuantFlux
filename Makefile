# What a change is compared with: the merge base of HEAD and this branch or commit. Never this branch's own name: a branch
# compared with itself has changed nothing, so the gates pass whatever it holds.
BASE ?= origin/main
export COVENANT_BASE ?= $(BASE)

# The lowest share of both packages the whole suite may cover, branches included. It was 94% on 25 December 2026.
COV_FLOOR ?= 90

.PHONY: check install lint dead-fixtures test coverage complexity contract-versions sprawl sprawl-update sprawl-accept-new
# Everything CI runs on a pull request, but for the audits that need the network (.github/workflows).
check: install lint dead-fixtures test coverage

install:
	uv sync --locked

# Every commit hook on every file. `covenant lint` among them holds the gates every repository on covenant passes:
# complexity, types, sprawl, copies, workflows, the boundary with covenant, contracts and their versions.
lint:
	uv run --no-sync pre-commit run --all-files --show-diff-on-failure

# Every test, or the files named in TESTS. CI gives each of its jobs a share.
TESTS ?= tests
test:
	uv run --no-sync pytest -n auto --dist loadfile --cov --cov-report= $(TESTS)

# Every fixture is used by some test. It collects the whole suite and runs none of it.
dead-fixtures:
	uv run --no-sync covenant lint dead-fixtures

# What the last run of the whole suite covered: every branch of the gate, and the floor for the rest.
coverage:
	uv run --no-sync coverage report --include='*/quantflux_exec/gate.py' --show-missing --fail-under=100
	uv run --no-sync coverage report --skip-covered --fail-under=$(COV_FLOOR)

# One gate alone, each also part of lint.
complexity:
	uv run --no-sync covenant lint complexity

# Every contract changed since the merge base with BASE carries the version bump its change class needs (covenant's
# change_classes.yaml); a deleted or renamed contract, or a stale data product port, fails too.
contract-versions:
	uv run --no-sync quantflux-contract-versions --base $(BASE) --root .

# No new dead code, test importing another test, fixture copied between files or copied block. What was there on
# 25 December 2026 is in .sprawl-baseline.json and .jscpd-baseline.json, which only shrink.
sprawl:
	uv run --no-sync covenant lint sprawl copies

# After fixing one: take it off the lists. It never adds one.
sprawl-update:
	uv run --no-sync covenant lint --fix sprawl copies

# Puts today's findings on the lists and prints each. Say why in the pull request.
sprawl-accept-new:
	uv run --no-sync covenant lint --accept-new sprawl copies
