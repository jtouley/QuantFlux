JSCPD = npx --yes jscpd@5.4.4 --baseline .jscpd-baseline.json

.PHONY: check sprawl sprawl-ci sprawl-update
check:
	uv sync --locked --no-editable
	uv run --no-sync ruff check .
	uv run --no-sync ruff format --check .
	uv run --no-sync pytest

# Fast sprawl checks (test imports, duplicate fixtures).
sprawl:
	uv run --no-sync python scripts/check_sprawl.py

# Every sprawl check, plus copy-paste detection. Baselines only shrink.
sprawl-ci:
	uv sync --locked --no-editable
	uv run --no-sync python scripts/check_sprawl.py --ci
	$(JSCPD) --fail-on-new-clones --new-only

# Rewrite both baselines from the current tree. Review the diff: it should shrink.
sprawl-update:
	uv run --no-sync python scripts/check_sprawl.py --update
	$(JSCPD) --update-baseline
