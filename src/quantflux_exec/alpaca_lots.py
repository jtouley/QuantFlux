"""What an account's activities say that Alpaca does not: lots, losses, day trades.

A short position is lots of negative size, at the price they were sold for.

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
from quantflux_exec.models import (
    EXCHANGE_TIME,
    LossSale,
    key_multiplier,
    key_underlying,
)
from quantflux_exec.options import read_key, share_basis

# Five trading days span at most eight calendar days, one holiday included.
DAY_TRADE_WINDOW_DAYS = 7
# Alpaca counts shares to nine decimals.
SHARE = Decimal("1e-9")


class Lot(NamedTuple):
    # Below zero for shares sold short.
    quantity: Decimal
    price: Decimal
    opened_on: date


class Unread(NamedTuple):
    """A corporate action or transfer that cannot be followed."""

    symbol: str
    what: str
    # None when it does not say. It is then taken to come last, and a review of the
    # position covers it whenever it was.
    at: datetime | None
    # Named even when the fills say that none of it is held.
    always: bool = False


class Walk(NamedTuple):
    # What is left of each opening, oldest first, by symbol.
    lots: dict[str, list[Lot]]
    losses: tuple[LossSale, ...]
    # One entry for each order that closed shares of a symbol opened earlier that day.
    day_trades: tuple[date, ...]
    # Splits and name changes that added up.
    applied: tuple[Adjustment, ...]
    # What is not known, by symbol.
    gaps: dict[str, str]

    def held(self, symbol: str) -> Decimal:
        return sum((lot.quantity for lot in self.lots.get(symbol, [])), Decimal(0))

    def last_bought(self, symbol: str) -> date | None:
        """The day shares were last added.

        The day-trade check asks whether a close today would undo something opened
        today, and adding to an old position does that too.
        """
        return max((lot.opened_on for lot in self.lots.get(symbol, [])), default=None)


def _close(lots: list[Lot], shares: Decimal, price: Decimal) -> tuple[list[Lot], bool]:
    """The lots a close leaves, first in first out, and whether it was at a loss.

    A loss against the average price counts as well as one against the lots closed:
    Alpaca itself uses the average within a day and first in first out after it. A
    short loses when it is bought back for more than it was sold for.
    """
    held = sum(lot.quantity for lot in lots)
    side = 1 if held > 0 else -1
    average = sum(lot.quantity * lot.price for lot in lots) / held
    loss, left = (price - average) * side < 0, []
    for lot in lots:
        used = min(abs(lot.quantity), shares)
        shares -= used
        loss = loss or (used > 0 and (price - lot.price) * side < 0)
        if abs(lot.quantity) > used:
            left.append(lot._replace(quantity=lot.quantity - side * used))
    return left, loss


class _Walker:
    def __init__(self, short_sales: frozenset[str]) -> None:
        # Fills Alpaca calls short sales. No other sale may open a short.
        self.short_sales = short_sales
        self.lots: dict[str, list[Lot]] = {}
        # What an option that was exercised or assigned had cost, by the event.
        self.premiums: dict[str, tuple[str, Decimal]] = {}
        self.losses: list[LossSale] = []
        self.opened: set[tuple[str, date]] = set()
        self.round_trips: dict[tuple[str, date, str], None] = {}
        self.applied: list[Adjustment] = []
        self.gaps: dict[str, str] = {}

    def held(self, symbol: str) -> Decimal:
        return sum((lot.quantity for lot in self.lots.get(symbol, [])), Decimal(0))

    def _lose(self, symbol: str, day: date) -> None:
        name = key_underlying(symbol)
        self.losses.append(LossSale(underlying=name, sold_on=day))

    def fill(self, fill: Fill) -> None:
        symbol, day = fill.instrument, fill.filled_at.astimezone(EXCHANGE_TIME).date()
        if fill.event is not None:
            self._event(fill, day)
            return
        held, short_sale = self.held(symbol), fill.fill_id in self.short_sales
        opens = held * fill.quantity >= 0
        # An option is sold to open without a mark of its own.
        may_open = fill.quantity > 0 or short_sale or key_multiplier(symbol) != 1
        if opens and may_open:
            self.opened.add((symbol, day))
            self._open(fill, day)
            return
        if (symbol, day) in self.opened:
            self.round_trips[(symbol, day, fill.broker_order_id)] = None
        if opens or short_sale or abs(fill.quantity) > abs(held):
            self._too_much(symbol, day)
            return
        self._shut(fill, day)

    def _event(self, fill: Fill, day: date) -> None:
        """An option that is gone, or the shares it moved. Nobody traded.

        Such shares can open a position, short as well, or take one past flat.
        """
        symbol, held = fill.instrument, self.held(fill.instrument)
        against = held * fill.quantity < 0
        if key_multiplier(symbol) != 1:
            if not against or abs(fill.quantity) > abs(held):
                self._too_much(symbol, day)
                return
            if fill.event != "expiry":
                # What it cost or brought in goes into the shares it moves, so that it
                # is no loss by itself.
                paid = sum(lot.quantity * lot.price for lot in self.lots[symbol]) / held
                self.premiums[fill.broker_order_id] = symbol, paid
                fill = fill.model_copy(update={"price": paid})
            self._shut(fill, day, judged=fill.event == "expiry")
            return
        if fill.broker_order_id in self.premiums:
            option, paid = self.premiums[fill.broker_order_id]
            basis = share_basis(read_key(option)[1], paid)
            fill = fill.model_copy(update={"price": basis})
        closes = min(abs(held), abs(fill.quantity)) if against else Decimal(0)
        sign = 1 if fill.quantity > 0 else -1
        if closes:
            self._shut(fill.model_copy(update={"quantity": sign * closes}), day)
        rest = fill.quantity - sign * closes
        if rest:
            self._open(fill.model_copy(update={"quantity": rest}), day)

    def _open(self, fill: Fill, day: date) -> None:
        lot = Lot(fill.quantity, fill.price, day)
        self.lots.setdefault(fill.instrument, []).append(lot)

    def _shut(self, fill: Fill, day: date, judged: bool = True) -> None:
        symbol = fill.instrument
        left, loss = _close(self.lots[symbol], abs(fill.quantity), fill.price)
        self.lots[symbol] = left
        if loss and judged:
            self._lose(symbol, day)

    def _too_much(self, symbol: str, day: date) -> None:
        self.gaps.setdefault(
            symbol, "its fills close more than they and the actions followed opened"
        )
        self.lots.pop(symbol, None)
        self._lose(symbol, day)  # not known, so counted as a loss

    def adjust(self, change: Adjustment) -> None:
        if change.kind == "review":
            self._review(change)
            return
        change = self._for_a_short(change)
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

    def _for_a_short(self, change: Adjustment) -> Adjustment:
        """A change read the other way round, when a short is what it fits.

        Which sign Alpaca gives the entries of a short is not documented. Either it
        counts shares and not whose they are, and both signs turn. Or the entry that
        adds shares settles the old debt, and the names of a name change turn.
        """
        old, new = change.to_instrument, change.from_instrument
        if change.removed > 0 and self.held(new) == -change.removed:
            return change.model_copy(
                update={"removed": -change.removed, "added": -change.added}
            )
        if change.kind != "name_change" or self.held(old) != -change.added:
            return change
        return change.model_copy(
            update={
                "from_instrument": old,
                "to_instrument": new,
                "removed": -change.added,
                "added": -change.removed,
            }
        )

    def _review(self, change: Adjustment) -> None:
        """The owner's reviewed position takes the place of all that came before."""
        symbol = change.to_instrument
        day = change.at.astimezone(EXCHANGE_TIME).date()
        self.gaps.pop(symbol, None)
        self.lots.pop(symbol, None)
        self._lose(symbol, day)  # what went before is not known, a loss included
        if change.added:
            price = change.cost_basis / change.added / key_multiplier(symbol)
            self.lots[symbol] = [Lot(change.added, price, day)]

    def unread(self, item: Unread) -> None:
        if item.always or self.held(item.symbol):
            self.gaps.setdefault(item.symbol, item.what)


def walk(
    fills: Iterable[Fill],
    adjustments: Sequence[Adjustment] = (),
    unread: Sequence[Unread] = (),
    short_sales: frozenset[str] = frozenset(),
) -> Walk:
    walker = _Walker(short_sales)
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
