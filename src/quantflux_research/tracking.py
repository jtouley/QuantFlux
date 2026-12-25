"""How a paper account's days compare with the backtester's on the same days.

The spec asks that the "live tracking error against the backtest stays within its
interval". Two readings of that both have to hold, because each alone lets something
through:

1. What the account made over the whole period lies inside the 95% interval of what
   the backtest made on the same days. Alone, an account that sat in cash would pass
   whenever that interval holds zero.
2. The tracking error (the root mean square of the daily differences) is under half of
   what an idle account's would have been, taken at the low end of its interval. An
   idle account's is the backtest's own daily movement. Half means that the account
   was nearer to the backtest than to doing nothing: one that is only 40% invested, or
   that left the market after two weeks, does not pass.

Both intervals are the backtester's own: circular blocks of 21 days, 1,000 draws. A
day whose close was not recorded is not skipped. The two are compared across it, so a
bad day cannot go missing.
"""

import math
import random
from collections.abc import Callable, Mapping, Set
from datetime import date
from pathlib import Path

from quantflux_research.backtest import (
    RESAMPLES,
    TRADING_DAYS,
    Backtester,
    Interval,
    Signal,
    StrategyFile,
    Strict,
    _percentiles,
    compound,
    load_bars,
    resample,
)
from quantflux_research.calendar import sessions

# The share of an idle account's tracking error that still counts as following.
FOLLOWS = 0.5


class Comparison(Strict):
    """Returns are fractions: 0.01 is 1%."""

    start: date
    # The last close compared, and the trading days up to it.
    end: date
    days: int
    signal: Signal
    account: float
    backtest: Interval
    # Yearly rates, as tracking error is usually given.
    tracking_error: float
    idle: Interval
    # Stocks of the universe, never traded, that lack a price on some day.
    without_every_price: int = 0

    @property
    def allowed(self) -> float:
        return FOLLOWS * self.idle.low

    @property
    def can_judge(self) -> bool:
        """Whether the backtest moved enough to tell following it from idling."""
        return self.idle.low > 0

    @property
    def problems(self) -> tuple[str, ...]:
        found = []
        if not self.backtest.low <= self.account <= self.backtest.high:
            found.append(
                f"the account made {self.account:.2%}, outside the backtest's "
                f"interval of {self.backtest.low:.2%} to {self.backtest.high:.2%}"
            )
        if self.can_judge and not self.tracking_error < self.allowed:
            found.append(
                f"a tracking error of {self.tracking_error:.1%} a year, over the "
                f"{self.allowed:.1%} allowed: half of an idle account's"
            )
        return tuple(found)


def _interval(
    values: list[float], statistic: Callable[[list[float]], float]
) -> Interval:
    rng = random.Random(0)
    drawn = [
        statistic([values[i] for i in resample(rng, len(values))])
        for _ in range(RESAMPLES)
    ]
    low, high = _percentiles(drawn)
    return Interval(estimate=statistic(values), low=low, high=high)


def _size(values: list[float]) -> float:
    return math.sqrt(sum(value**2 for value in values) / len(values))


def _calendar(
    tester: Backtester, start: date, last: date, traded: Set[str]
) -> list[date]:
    """The sessions to compare: from `start` to `last`, or as far as prices reach.

    The benchmark and every stock the account traded must have a price on each.
    """
    needed = sorted({tester.research.benchmark} | traded)
    newest = min(tester.bars.last_day(symbol) or date.min for symbol in needed)
    if newest <= start:
        raise ValueError("The lake has no prices for the paper days yet")
    days = sessions(start, min(newest, last))
    for symbol in needed:
        absent = [day for day in days if tester.bars.on(symbol, day) is None]
        if absent:
            raise ValueError(f"{len(absent)} prices are missing, first {absent[0]}")
    return days


def compare(
    lake: Path,
    strategy: StrategyFile,
    sha: str,
    closes: Mapping[date, float],
    traded: Set[str],
) -> Comparison:
    """Compare the account's known closes with the backtest over the same days.

    The first close is the one before the account's first fill. The backtester decides
    on it and buys at the next, so both start from cash. Raises ValueError when the
    two cannot be compared.
    """
    start, last = min(closes), max(closes)
    symbols = strategy.universe | {strategy.research.benchmark} | traded
    tester = Backtester(lake, strategy, sha, load_bars(lake, set(symbols)))
    calendar = _calendar(tester, start, last, traded)
    known = [day for day in sorted(closes) if day <= calendar[-1]]
    if len(known) < 2:
        raise ValueError("There is no day yet to compare")
    signal, series = tester.forward(calendar)
    made = dict(zip(series.days, series.returns, strict=True))
    ours, theirs = [], []
    for before, after in zip(known, known[1:], strict=False):
        span = [made[day] for day in calendar if before < day <= after]
        ours.append(closes[after] / closes[before] - 1)
        theirs.append(compound(span) - 1)
    end = known[-1]
    daily = [made[day] for day in calendar if start < day <= end]
    yearly = math.sqrt(TRADING_DAYS * len(ours) / len(daily))
    gaps = {
        symbol: sum(tester.bars.on(symbol, day) is None for day in calendar)
        for symbol in strategy.universe
    }
    return Comparison(
        start=start,
        end=end,
        days=len(daily),
        signal=signal,
        account=closes[end] / closes[start] - 1,
        backtest=_interval(daily, lambda values: compound(values) - 1),
        tracking_error=yearly
        * _size([a - b for a, b in zip(ours, theirs, strict=True)]),
        idle=_interval(theirs, lambda values: yearly * _size(values)),
        without_every_price=sum(count > 0 for count in gaps.values()),
    )
