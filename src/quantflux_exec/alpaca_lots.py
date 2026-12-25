"""What an account's activities say that Alpaca does not: lots, losses, day trades.

Alpaca's account object no longer holds a day-trade count, and it never gave the
day a position was opened or the sales made at a loss. All three follow from the
complete list of fills, with the splits and name changes between them, which this
module walks once, oldest first. It is pure.

A step that does not add up is never guessed at. It leaves a gap: words that say what
is not known of that stock, until the owner reviews the position.
"""

from collections.abc import Iterable, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import NamedTuple

from quantflux_exec.broker import Adjustment, Fill, timeline
from quantflux_exec.models import EXCHANGE_TIME, LossSale

# Five trading days span at most eight calendar days, one holiday included.
DAY_TRADE_WINDOW_DAYS = 7
# Alpaca counts shares to nine decimals.
SHARE = Decimal("1e-9")


class Lot(NamedTuple):
    quantity: Decimal
    price: Decimal
    bought_on: date


class Unread(NamedTuple):
    """A corporate action or transfer that cannot be followed."""

    symbol: str
    what: str
    # None when it does not say. It is then taken to come last, and a review of the
    # position covers it whenever it was.
    at: datetime | None


class Walk(NamedTuple):
    # What is left of each buy, oldest first, by symbol.
    lots: dict[str, list[Lot]]
    losses: tuple[LossSale, ...]
    # One entry for each order that sold shares of a symbol bought earlier that day.
    day_trades: tuple[date, ...]
    # Splits and name changes that added up.
    applied: tuple[Adjustment, ...]
    # What is not known, by symbol.
    gaps: dict[str, str]

    def held(self, symbol: str) -> Decimal:
        return sum((lot.quantity for lot in self.lots.get(symbol, [])), Decimal(0))

    def last_bought(self, symbol: str) -> date | None:
        """The day shares were last added.

        The day-trade check asks whether a sale today would close something bought
        today, and adding to an old position does that too.
        """
        return max((lot.bought_on for lot in self.lots.get(symbol, [])), default=None)


def _sell(lots: list[Lot], quantity: Decimal, price: Decimal) -> tuple[list[Lot], bool]:
    """The lots a sale leaves, first in first out, and whether it was at a loss.

    A loss against the average cost counts as well as one against the lots sold:
    Alpaca itself uses the average within a day and first in first out after it.
    """
    held = sum(lot.quantity for lot in lots)
    average = sum(lot.quantity * lot.price for lot in lots) / held
    loss, left = price < average, []
    for lot in lots:
        used = min(lot.quantity, quantity)
        quantity -= used
        loss = loss or (used > 0 and price < lot.price)
        if lot.quantity > used:
            left.append(lot._replace(quantity=lot.quantity - used))
    return left, loss


class _Walker:
    def __init__(self) -> None:
        self.lots: dict[str, list[Lot]] = {}
        self.losses: list[LossSale] = []
        self.bought: set[tuple[str, date]] = set()
        self.round_trips: dict[tuple[str, date, str], None] = {}
        self.applied: list[Adjustment] = []
        self.gaps: dict[str, str] = {}

    def held(self, symbol: str) -> Decimal:
        return sum((lot.quantity for lot in self.lots.get(symbol, [])), Decimal(0))

    def _lose(self, symbol: str, day: date) -> None:
        self.losses.append(LossSale(underlying=symbol, sold_on=day))

    def fill(self, fill: Fill) -> None:
        symbol, day = fill.instrument, fill.filled_at.astimezone(EXCHANGE_TIME).date()
        if fill.quantity > 0:
            self.bought.add((symbol, day))
            self.lots.setdefault(symbol, []).append(Lot(fill.quantity, fill.price, day))
            return
        if (symbol, day) in self.bought:
            self.round_trips[(symbol, day, fill.broker_order_id)] = None
        if -fill.quantity > self.held(symbol):
            self.gaps.setdefault(
                symbol, "its fills sell more than they and the actions followed bought"
            )
            self.lots.pop(symbol, None)
            self._lose(symbol, day)  # not known, so counted as a loss
            return
        left, loss = _sell(self.lots[symbol], -fill.quantity, fill.price)
        self.lots[symbol] = left
        if loss:
            self._lose(symbol, day)

    def adjust(self, change: Adjustment) -> None:
        if change.kind == "review":
            self._review(change)
            return
        source, target = change.from_instrument, change.to_instrument
        fits = self.held(source) == change.removed
        if not fits or (source != target and self.held(target)):
            for symbol in (source, target):
                self.gaps.setdefault(
                    symbol,
                    f"Alpaca posted a {change.kind.replace('_', ' ')} of "
                    f"{change.removed:f} {source} into {change.added:f} {target}, and "
                    f"its fills give {self.held(source):f} {source}",
                )
            return
        ratio = change.added / change.removed
        self.lots[target] = [
            lot._replace(
                quantity=(lot.quantity * ratio).quantize(SHARE), price=lot.price / ratio
            )
            for lot in self.lots.pop(source)
        ]
        # A ratio with no end in decimals leaves dust: the last lot takes it up.
        dust = change.added - self.held(target)
        last = self.lots[target][-1]
        self.lots[target][-1] = last._replace(quantity=last.quantity + dust)
        if source != target:  # a loss on the old name is one on the new
            self.losses += [
                loss.model_copy(update={"underlying": target})
                for loss in self.losses
                if loss.underlying == source
            ]
        self.applied.append(change)

    def _review(self, change: Adjustment) -> None:
        """The owner's reviewed position takes the place of all that came before."""
        symbol = change.to_instrument
        day = change.at.astimezone(EXCHANGE_TIME).date()
        self.gaps.pop(symbol, None)
        self.lots.pop(symbol, None)
        self._lose(symbol, day)  # what went before is not known, a loss included
        if change.added:
            price = change.cost_basis / change.added
            self.lots[symbol] = [Lot(change.added, price, day)]

    def unread(self, item: Unread) -> None:
        if self.held(item.symbol):
            self.gaps.setdefault(item.symbol, item.what)


def walk(
    fills: Iterable[Fill],
    adjustments: Sequence[Adjustment] = (),
    unread: Sequence[Unread] = (),
) -> Walk:
    walker = _Walker()
    reviewed = {
        change.to_instrument for change in adjustments if change.kind == "review"
    }
    undated = [
        item for item in unread if item.at is None and item.symbol not in reviewed
    ]
    dated = [item for item in unread if item.at is not None]
    for step in (*timeline(fills, [*adjustments, *dated]), *undated):
        if isinstance(step, Adjustment):
            walker.adjust(step)
        elif isinstance(step, Unread):
            walker.unread(step)
        else:
            walker.fill(step)
    return Walk(
        {symbol: lots for symbol, lots in walker.lots.items() if lots},
        tuple(walker.losses),
        tuple(day for _, day, _ in walker.round_trips),
        tuple(walker.applied),
        walker.gaps,
    )
