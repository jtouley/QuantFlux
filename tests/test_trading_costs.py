"""The declared spread table: its figures, its floor and what it refuses."""

from typing import Any

import pytest
from pydantic import ValidationError

from quantflux_research.trading_costs import LEVELS, TradingCosts, trading_costs

COSTS = trading_costs()
# Half of the relative effective spreads in the paper's Table 4, in percent, by
# market value from under $100m to $2bn-$5bn.
LEAST_MEDIAN = (0.992, 0.359, 0.167, 0.099, 0.072, 0.045)
MIDDLE_MEAN = (1.499, 0.625, 0.267, 0.139, 0.088, 0.074)


def test_the_table_is_the_papers_under_the_stated_rules() -> None:
    rows = tuple(reversed(COSTS.half_spread_bps))
    assert [r.low for r in rows] == pytest.approx([x * 50 for x in LEAST_MEDIAN])
    assert [r.middle for r in rows] == pytest.approx([x * 50 for x in MIDDLE_MEAN])
    assert [r.high for r in rows] == pytest.approx([x * 100 for x in MIDDLE_MEAN])
    assert COSTS.judge_under == "high"


def test_cost_rises_as_dollar_volume_falls_and_never_under_the_tick() -> None:
    volumes = (5e10, 13_559_000, 13_558_999, 2e6, 6e5, 2e5, 1e5, 0)
    for level in LEVELS:
        charged = [COSTS.half_spread(v, 100, level) for v in volumes]
        assert charged == sorted(charged) and charged[0] == charged[1] < charged[2]
    # The largest stocks keep the top row: the tick alone would say 0.1 bps.
    assert COSTS.half_spread(5e10, 500, "low") == 2.25
    # Half a cent on a $1 stock is 50 bps, more than its row.
    assert COSTS.half_spread(5e10, 1, "high") == 50


def test_what_is_not_known_has_no_cost() -> None:
    assert COSTS.half_spread(None, 10, "high") is None
    assert COSTS.half_spread(1e6, None, "high") is None
    assert COSTS.half_spread(0, 10, "high") == 149.9  # known, and the dearest
    for volume, price in ((1e6, 0), (-1, 10), (float("nan"), 10), (1e6, float("nan"))):
        with pytest.raises(ValueError, match="above zero"):
            COSTS.half_spread(volume, price, "high")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda rows: rows[0].update(low=9), "rise"),
        (lambda rows: rows.reverse(), "Rows fall"),
        (lambda rows: rows.pop(), "starts at 0"),
        (lambda rows: rows[0].update(high=9), "high falls"),
    ],
)
def test_a_table_that_makes_no_sense_does_not_load(change: Any, message: str) -> None:
    data = COSTS.model_dump(mode="json")
    change(data["half_spread_bps"])
    with pytest.raises(ValidationError, match=message):
        TradingCosts.model_validate(data)
