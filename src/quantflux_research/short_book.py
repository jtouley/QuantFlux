"""An account that may be short: `backtest.simulate` for a strategy with short legs.

Decisions and fills are the backtester's: decide at a close, trade at the next,
paying the assumed half-spread plus slippage each way. What a short adds:

- It owes the stock. What it owes grows with the total return, so a dividend that
  goes ex while short is paid by the account, not received.
- A borrow fee for every calendar day held, on what is owed.
- Margin is checked at each day's worst moment, every short at its high and every
  long at its low, before the close is known. An account under its maintenance
  requirement buys back every short at those highs. That is never better than the
  open or the price that broke the rule.
- An account worth nothing or less ends that day and stays ended.
- A stock that stops trading, or passes to another security, cannot be bought back
  at a price anyone knows. It is closed at the higher of its last close and the
  price it was sold short at, so it never counts as a win, and it is counted.
- Every gain on a short is short-term.
"""

from dataclasses import dataclass
from datetime import date

from quantflux_research.backtest import (
    Costs,
    Ledger,
    Position,
    Series,
    Targets,
    Taxes,
    _buy,
    _revalue,
    _sell,
    half_spread,
    tradable,
)
from quantflux_research.features import Bar, Bars
from quantflux_research.shorting import Shorting
from quantflux_research.trading_costs import Level

DUST = 1e-9


@dataclass
class Short:
    owed: float  # what buying it all back costs at the last bar
    sold: float  # what it was sold for
    last: Bar
    held_until: date


def _known[T](value: T | None, day: date) -> T:
    """A bar or price the account cannot do its sums without."""
    if value is None:
        raise ValueError(f"A position on {day} has no bar or price to value it at")
    return value


def _moved(last: Bar, bar: Bar | None, extreme: float | None) -> float:
    """The growth from the last bar to one extreme of the day, in total return."""
    if bar is None:
        return 1.0
    if extreme is None or bar.raw_close is None:
        raise ValueError(f"A bar on {bar.day} has no high or low: margin is unknown")
    return bar.close / last.close * extreme / bar.raw_close


def _price(last: Bar, bar: Bar | None, extreme: float | None) -> float:
    return _known(last.raw_close if bar is None else extreme, last.day)


class Book:
    def __init__(
        self,
        bars: Bars,
        costs: Costs,
        level: Level,
        fee: float,
        rules: Shorting,
        series: Series,
    ) -> None:
        self.bars, self.costs, self.level = bars, costs, level
        self.fee, self.rules, self.series = fee, rules, series
        self.cash = 1.0
        self.longs: dict[str, Position] = {}
        self.shorts: dict[str, Short] = {}
        self.ledger = Ledger()

    @property
    def equity(self) -> float:
        owned = sum(p.value for p in self.longs.values())
        return self.cash + owned - sum(s.owed for s in self.shorts.values())

    def _pay(self, amount: float, bar: Bar) -> None:
        """The cost of trading `amount`, priced on a bar whose cost is known."""
        spread = half_spread(bar, self.level)
        if spread is None:
            raise ValueError(f"No dollar volume on {bar.day}: no known cost")
        cost = amount * (spread + self.costs.slippage_bps) / 10_000
        self.cash -= cost
        self.series.costs += cost
        self.series.turnover += amount

    # Trades --------------------------------------------------------------------

    def buy(self, symbol: str, amount: float, day: date) -> None:
        bar = _known(self.bars.on(symbol, day), day)
        position = self.longs.setdefault(symbol, Position())
        position.last = bar
        _buy(position, amount, day)
        position.held_until = self.bars.series_end(symbol, day)
        self.cash -= amount
        self._pay(amount, bar)

    def sell(self, symbol: str, amount: float, day: date) -> None:
        position = self.longs[symbol]
        _sell(position, amount, day, self.ledger)
        self.cash += amount
        self._pay(amount, _known(position.last, day))
        if position.value <= DUST:
            del self.longs[symbol]

    def short(self, symbol: str, amount: float, day: date) -> None:
        bar = _known(self.bars.on(symbol, day), day)
        end = _known(self.bars.series_end(symbol, day), day)
        held = self.shorts.setdefault(symbol, Short(0.0, 0.0, bar, end))
        held.owed += amount
        held.sold += amount
        self.cash += amount
        self._pay(amount, bar)

    def cover(self, symbol: str, amount: float) -> None:
        held = self.shorts[symbol]
        sold = held.sold * amount / held.owed
        self.ledger.short_term += sold - amount
        held.owed -= amount
        held.sold -= sold
        self.cash -= amount
        self._pay(amount, held.last)
        if held.owed <= DUST:
            del self.shorts[symbol]

    # A day ---------------------------------------------------------------------

    def day(
        self,
        day: date,
        nights: int,
        targets: dict[str, float] | None,
        final: bool,
        taxes: Taxes | None,
    ) -> None:
        """One session: what was held through it, then the trades at its close.
        `taxes` are given on the last session of a year."""
        self.charge_fee(nights)
        self.close_ended(day)
        self.check_margin(day)
        if self.series.ended_on is not None:
            return
        self.mark(day)
        if targets is not None:
            self.fill(targets, day)
        if final:
            self.close_all(day)
        if taxes is not None:
            self.pay_tax(taxes)
        if self.equity <= 0:
            self.end(day, self.equity)

    def charge_fee(self, days: int) -> None:
        owed = sum(s.owed for s in self.shorts.values())
        fee = owed * self.fee * days / self.rules.borrow_fee_days
        self.cash -= fee
        self.series.borrow_paid += fee

    def close_ended(self, day: date) -> None:
        for symbol, position in list(self.longs.items()):
            if position.held_until is None or position.held_until < day:
                self.series.notes.append(
                    f"{symbol} has no known return after {position.held_until}; sold "
                    "at its last close"
                )
                self.sell(symbol, position.value, day)
        for symbol, held in list(self.shorts.items()):
            if held.held_until < day:
                held.owed = max(held.owed, held.sold)
                self.cover(symbol, held.owed)
                self.series.stopped_while_short += 1
                self.series.notes.append(
                    f"{symbol} stopped trading while short after {held.held_until}; "
                    "closed at the higher of its last close and its sale price"
                )

    def check_margin(self, day: date) -> None:
        """Buy every short back at its high if the day's worst moment breaks margin."""
        if not self.shorts:
            return
        equity, needed = self.cash, 0.0
        for symbol, position in self.longs.items():
            bar, last = self.bars.on(symbol, day), _known(position.last, day)
            low = bar.raw_low if bar else None
            value = position.value * _moved(last, bar, low)
            equity += value
            needed += value * self.rules.long_share(_price(last, bar, low))
        highs = {}
        for symbol, held in self.shorts.items():
            bar = self.bars.on(symbol, day)
            high = bar.raw_high if bar else None
            highs[symbol] = held.owed * _moved(held.last, bar, high)
            equity -= highs[symbol]
            price = _price(held.last, bar, high)
            needed += highs[symbol] * self.rules.short_share(price)
        if equity >= needed:
            return
        before = self.cash
        for symbol, owed in highs.items():
            self.shorts[symbol].owed = owed
            self.cover(symbol, owed)
        self.series.forced_covers += len(highs)
        # What is left at that moment: the costs of covering came off as well.
        left = equity + sum(highs.values()) + self.cash - before
        if left <= 0:
            self.end(day, left)

    def end(self, day: date, left: float) -> None:
        self.cash, self.longs, self.shorts = 0.0, {}, {}
        self.series.ended_on = day
        self.series.notes.append(
            f"The account was worth {left:.2f} of its starting value on {day}: it "
            "ended there"
        )

    def mark(self, day: date) -> None:
        for symbol, position in self.longs.items():
            _revalue(position, self.bars.on(symbol, day))
        for symbol, held in self.shorts.items():
            bar = self.bars.on(symbol, day)
            if bar is not None:
                held.owed *= bar.close / held.last.close
                held.last = bar

    def _scale(self, targets: dict[str, float], day: date) -> float:
        """How much of the targets the account may open under its margin."""
        needed = 0.0
        for symbol, weight in targets.items():
            bar = _known(self.bars.on(symbol, day), day)
            share = self.rules.long_share if weight > 0 else self.rules.short_share
            kept = share(_known(bar.raw_close, day))
            needed += abs(weight) * max(self.rules.initial_margin, kept)
        return min(1.0, 1 / needed) if needed else 1.0

    def fill(self, targets: dict[str, float], day: date) -> None:
        """Trade to the targets, as shares of the equity before any of it."""
        names = sorted({*self.longs, *self.shorts, *targets})
        names = [s for s in names if tradable(self.bars.on(s, day))]
        targets = {s: targets.get(s, 0.0) for s in names}
        size = self.equity * self._scale(targets, day)
        # What frees cash and margin first, then what uses it.
        for symbol in names:
            more_long, more_short = self._changes(symbol, targets[symbol] * size)
            if more_long < -DUST:
                self.sell(symbol, -more_long, day)
            if more_short < -DUST:
                self.cover(symbol, -more_short)
        for symbol in names:
            more_long, more_short = self._changes(symbol, targets[symbol] * size)
            if more_long > DUST:
                self.buy(symbol, more_long, day)
            if more_short > DUST:
                self.short(symbol, more_short, day)

    def _changes(self, symbol: str, target: float) -> tuple[float, float]:
        """How far a stock's long and short values are from a signed target."""
        have = self.longs[symbol].value if symbol in self.longs else 0.0
        owed = self.shorts[symbol].owed if symbol in self.shorts else 0.0
        return max(target, 0.0) - have, max(-target, 0.0) - owed

    def close_all(self, day: date) -> None:
        for symbol in list(self.longs):
            self.sell(symbol, self.longs[symbol].value, day)
        for symbol in list(self.shorts):
            self.cover(symbol, self.shorts[symbol].owed)

    def pay_tax(self, taxes: Taxes) -> None:
        owed = self.ledger.tax(taxes)
        self.cash -= owed
        self.series.taxes += owed

    def exposure(self) -> tuple[float, float]:
        """Gross and net, as shares of the equity."""
        equity = self.equity
        if equity <= 0:
            return 0.0, 0.0
        owned = sum(p.value for p in self.longs.values())
        owed = sum(s.owed for s in self.shorts.values())
        return (owned + owed) / equity, (owned - owed) / equity


def simulate_book(
    bars: Bars,
    calendar: list[date],
    decide: Targets,
    decision_days: set[date],
    costs: Costs,
    taxes: Taxes,
    level: Level,
    fee: float,
    rules: Shorting,
) -> Series:
    """Daily returns of following `decide`, whose negative weights are shorts."""
    series = Series(days=[], returns=[])
    book = Book(bars, costs, level, fee, rules, series)
    last = len(calendar) - 1
    equity, pending = 1.0, None
    for index, day in enumerate(calendar):
        if series.ended_on is None:
            nights = (day - calendar[index - 1]).days if index else 0
            year_ends = index == last or calendar[index + 1].year != day.year
            book.day(day, nights, pending, index == last, taxes if year_ends else None)
        gross, net = book.exposure()
        series.gross.append(gross)
        series.net.append(net)
        series.days.append(day)
        series.returns.append(book.equity / equity - 1 if equity else 0.0)
        equity = book.equity
        decides = day in decision_days and index != last
        pending = decide(day) if decides else None
    return series
