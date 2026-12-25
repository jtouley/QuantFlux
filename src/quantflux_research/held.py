"""The backtest as this gateway could have run it.

`backtest.simulate` trims every position back to equal weight at each rebalance, never
stops out and always finds a buyer. The gateway cannot do the first, since only a
flatten of a whole position goes out beside a resting stop, and does the other two. An
account that follows a strategy faithfully therefore drifts away from it, whatever the
threshold (measured: `tracking`).

So this book buys an equal share of the account at the close after a decision, holds
the position whole until a later decision drops it, and takes two facts from the
account's own ledger: the stops that filled, and the days the gate's loss limits
refused entries. Choices are not taken over. An account that sold early, bought
something else or stayed out gets no help from it.
"""

from collections.abc import Mapping, Set
from dataclasses import dataclass, field
from datetime import date

from quantflux_research.backtest import Costs, Targets
from quantflux_research.decide import rotate
from quantflux_research.features import Bars

# What each trade costs besides the strategy's own slippage. Flat, because the spread in
# the price table is an estimate from daily highs and lows, not one anyone paid, and a
# paper account fills near the last trade.
HALF_SPREAD_BPS = 5


@dataclass(frozen=True)
class Facts:
    """What the ledger says happened to the account and was nobody's choice."""

    # Fill price of each stop as a share of that day's close, by day and symbol.
    stopped: Mapping[date, Mapping[str, float]] = field(default_factory=dict)
    locked: Set[date] = frozenset()


@dataclass
class _Held:
    value: float
    close: float
    day: date  # of that close


class _Book:
    def __init__(self, bars: Bars, costs: Costs) -> None:
        self.bars, self.costs = bars, costs
        self.cash = 1.0
        self.held: dict[str, _Held] = {}

    @property
    def worth(self) -> float:
        return self.cash + sum(item.value for item in self.held.values())

    @property
    def _rate(self) -> float:
        return (HALF_SPREAD_BPS + self.costs.slippage_bps) / 10_000

    def mark(self, day: date) -> None:
        for symbol, item in self.held.items():
            bar = self.bars.on(symbol, day)
            if bar is not None:
                item.value *= bar.close / item.close
                item.close, item.day = bar.close, bar.day

    def leave(self, day: date) -> set[str]:
        """Sell at its last close what has no known return any more, and name it.

        A ticker that passes to another company, or a stock that stopped trading:
        the backtester ends such a position in the same way.
        """
        gone = set()
        for symbol in self.held:
            last = self.bars.series_end(symbol, self.held[symbol].day)
            if last is None or last < day:
                gone.add(symbol)
        for symbol in gone:
            self.cash += self.held.pop(symbol).value * (1 - self._rate)
        return gone

    def sell(self, symbol: str, day: date, at: float = 1.0) -> None:
        """Sell the whole position, at a share of the day's close."""
        bar = self.bars.on(symbol, day)
        if bar is not None and symbol in self.held:
            value = self.held.pop(symbol).value
            self.cash += value * at * (1 - self._rate)

    def buy(self, symbol: str, day: date, amount: float) -> None:
        bar = self.bars.on(symbol, day)
        amount = min(amount, self.cash)
        if bar is not None and symbol not in self.held and amount > 1e-9:
            self.cash -= amount
            self.held[symbol] = _Held(amount / (1 + self._rate), bar.close, day)


def _trade(book: _Book, day: date, wanted: Mapping[str, float], locked: bool) -> None:
    """Sell and buy as `decide.rotate` says: the loop's own rule."""
    sell, buy = rotate(wanted, book.held.keys())
    for symbol in sell:
        book.sell(symbol, day)
    if not locked:
        worth = book.worth
        for symbol, weight in buy:
            book.buy(symbol, day, worth * weight)


def held_returns(
    bars: Bars,
    calendar: list[date],
    decide: Targets,
    decision_days: Set[date],
    costs: Costs,
    facts: Facts,
) -> tuple[list[float], int]:
    """Daily returns after the first day of `calendar`, and the days with a position.

    A stock wanted on a locked day is bought on the first day after it. One that was
    stopped out is not wanted again before the next decision.
    """
    book, wanted, returns, days_held = _Book(bars, costs), {}, [], 0
    for before, day in zip(calendar, calendar[1:], strict=False):
        opened = book.worth
        if before in decision_days:
            wanted = decide(before)
        for symbol in book.leave(day):  # the new holder of a ticker is not the pick
            wanted.pop(symbol, None)
        book.mark(day)
        for symbol, at in facts.stopped.get(day, {}).items():
            book.sell(symbol, day, at)
            wanted.pop(symbol, None)
        _trade(book, day, wanted, day in facts.locked)
        days_held += bool(book.held)
        returns.append(book.worth / opened - 1)
    return returns, days_held
