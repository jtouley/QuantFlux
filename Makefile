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
	uv run --no-sync python scripts/check_jscpd_baseline.py

# Drop fixed findings from both baselines. check_sprawl.py never adds here (that
# takes --accept-new); jscpd --update-baseline also adds new clones, so review the
# diff: it should only shrink.
sprawl-update:
	uv run --no-sync python scripts/check_sprawl.py --update
	$(JSCPD) --update-baseline
