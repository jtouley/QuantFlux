"""How a paper account's days compare with the backtester's on the same days.

The spec asks that the "live tracking error against the backtest stays within its
interval". Two readings of that both have to hold, because each alone lets something
through:

1. What the account made over the whole period lies inside the 95% interval of what
   the backtest made on the same days. Alone, an account that sat in cash would pass
   whenever that interval holds zero.
2. The tracking error (the root mean square of the daily differences) is under 40% of
   what an idle account's would have been, taken at the low end of its interval. An
   idle account's is the backtest's own daily movement.

The backtest here is `held`: the one this gateway could have run, with the account's own
stop-outs and the days the gate's loss limits kept entries out.

Calibration (2026-12-25). Seven price signals, 3 to 20 stocks at a time, weekly and
monthly, each on 60 stocks drawn at random from the 300 most traded, in 43 windows of 40
days: 2,256 cases. The windows overlap, so there are about nine separate stretches and
not 43. A simulated person followed each through the gateway's rules: whole shares, no
trimming, ten entries a day, a 10% stop set off by the day's low, loss limits of 2% and
10%, fills at the day's average price. Share that passes both rules:

    threshold                         30%   40%   50%   60%
    follows it                        82%   91%   95%   97%
    follows it, bought at the close   87%   93%   95%   96%
    follows it, bought at the open    49%   65%   75%   82%
    follows it, $10,000 account       58%   76%   87%   92%
    follows it, 5% stops              69%   82%   88%   92%
    80% invested                      42%   78%   90%   94%
    60% invested                       0%    1%   29%   69%
    40% invested                       0%    0%    0%    0%
    in cash, or left after 10 days     0%    0%    0%    0%
    another signal, or random picks    0%    0%    0%    0%
    a week all in the worst stock      0%    1%    2%    3%
    a week all in a poor stock         4%    9%   16%   22%

The 60% account decides the threshold: 45% would let 7% of those through. In the worst
stretch 76% of the followers passed. Rule 1 alone passes 99% of the followers and 74% of
the accounts in cash, so rule 2 decides nearly every case. Against the plain backtester,
which trims to equal weights and never stops out, 43% of the followers passed at 40%,
and no threshold told them from a 60% account. One follower in ten could not be judged,
because the backtest held something on under half of the days.

Both intervals are the backtester's own: circular blocks of 21 days, 1,000 draws. A
day whose close was not recorded is not skipped. The two are compared across it, so a
bad day cannot go missing.
"""

import math
import random
from collections.abc import Callable, Mapping, Set
from datetime import date
from pathlib import Path

import duckdb

from quantflux_exec.evidence import Evidence, new_york_day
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
from quantflux_research.build import latest_build
from quantflux_research.calendar import sessions
from quantflux_research.held import Facts, held_returns

# The share of an idle account's tracking error that still counts as following. Set by
# the calibration above.
FOLLOWS = 0.4
# The share of the days on which the backtest must hold something to be followed.
MARKET_SHARE = 0.5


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
    # Days the backtest held anything, and days the gate's loss limits kept both out.
    held: int
    locked: int
    # What the backtest made without the account's stop-outs and lock days.
    undisturbed: float
    # Stocks of the universe, never traded, that lack a price on some day.
    without_every_price: int = 0

    @property
    def allowed(self) -> float:
        return FOLLOWS * self.idle.low

    @property
    def can_judge(self) -> bool:
        """Whether the backtest moved enough to tell following it from idling."""
        return self.idle.low > 0 and self.held >= MARKET_SHARE * self.days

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
                f"{self.allowed:.1%} allowed: {FOLLOWS:.0%} of an idle account's"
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


def _facts(lake: Path, evidence: Evidence) -> Facts:
    """The account's stop fills as shares of that day's traded close, and its locks."""
    fills = {
        (new_york_day(trade.filled_at), trade.instrument): float(trade.price)
        for trade in evidence.stopped
    }
    if not fills:
        return Facts(locked=evidence.locked)
    found = latest_build(lake)
    if found is None:
        raise ValueError("No warehouse has been built; run quantflux-build")
    with duckdb.connect(str(found[1]), read_only=True) as connection:
        rows = connection.execute(
            "SELECT day, symbol, raw_close FROM marts.fct_daily_bars "
            "WHERE list_contains(?, symbol) AND list_contains(?, day)",
            [sorted({s for _, s in fills}), sorted({d for d, _ in fills})],
        ).fetchall()
    closes = {(day, symbol): float(close) for day, symbol, close in rows if close}
    shares: dict[date, dict[str, float]] = {}
    for (day, symbol), price in fills.items():
        if (day, symbol) in closes:
            shares.setdefault(day, {})[symbol] = price / closes[day, symbol]
    return Facts(stopped=shares, locked=evidence.locked)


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
    evidence: Evidence,
) -> Comparison:
    """Compare the account's known closes with the backtest over the same days.

    The first close is the one before the account's first fill. The backtester decides
    on it and buys at the next, so both start from cash. Raises ValueError when the
    two cannot be compared.
    """
    start, last = min(closes), max(closes)
    traded = {trade.instrument for trade in evidence.trades}
    symbols = strategy.universe | {strategy.research.benchmark} | traded
    tester = Backtester(lake, strategy, sha, load_bars(lake, set(symbols)))
    calendar = _calendar(tester, start, last, traded)
    known = [day for day in sorted(closes) if day <= calendar[-1]]
    if len(known) < 2:
        raise ValueError("There is no day yet to compare")
    signal, targets, decisions = tester.forward(calendar)

    def run(facts: Facts) -> tuple[list[float], int]:
        costs = strategy.research.costs
        return held_returns(tester.bars, calendar, targets, decisions, costs, facts)

    returns, held = run(_facts(lake, evidence))
    made = dict(zip(calendar[1:], returns, strict=True))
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
        held=held,
        locked=len(evidence.locked & set(calendar[1:])),
        undisturbed=compound(run(Facts())[0]) - 1,
        without_every_price=sum(count > 0 for count in gaps.values()),
    )
