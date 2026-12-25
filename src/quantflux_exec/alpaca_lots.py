"""What an account's fills say that Alpaca does not: lots, loss sales, day trades.

Alpaca's account object no longer holds a day-trade count, and it never gave the
day a position was opened or the sales made at a loss. All three follow from the
complete list of fills, which this module walks once, oldest first. It is pure.
"""

from collections.abc import Iterable
from datetime import date
from decimal import Decimal
from typing import NamedTuple

from quantflux_exec.broker import BrokerError, Fill
from quantflux_exec.models import EXCHANGE_TIME, LossSale

# Five trading days span at most eight calendar days, one holiday included.
DAY_TRADE_WINDOW_DAYS = 7


class Lot(NamedTuple):
    quantity: Decimal
    price: Decimal
    bought_on: date


class Walk(NamedTuple):
    # What is left of each buy, oldest first, by symbol.
    lots: dict[str, list[Lot]]
    losses: tuple[LossSale, ...]
    # One entry for each order that sold shares of a symbol bought earlier that day.
    day_trades: tuple[date, ...]

    def held(self, symbol: str) -> Decimal:
        return sum((lot.quantity for lot in self.lots.get(symbol, [])), Decimal(0))

    def last_bought(self, symbol: str) -> date:
        """The day shares were last added.

        The day-trade check asks whether a sale today would close something bought
        today, and adding to an old position does that too.
        """
        return max(lot.bought_on for lot in self.lots[symbol])


def _sell(lots: list[Lot], quantity: Decimal, price: Decimal) -> tuple[list[Lot], bool]:
    """The lots a sale leaves, first in first out, and whether it was at a loss.

    A loss against the average cost counts as well as one against the lots sold:
    Alpaca itself uses the average within a day and first in first out after it.
    """
    held = sum(lot.quantity for lot in lots)
    if quantity > held:
        raise BrokerError(
            "The account's fills sell more than they bought. This adapter follows "
            "long positions only, from a new account's first order. A short sale, a "
            "stock split or a transfer breaks that."
        )
    average = sum(lot.quantity * lot.price for lot in lots) / held
    loss, left = price < average, []
    for lot in lots:
        used = min(lot.quantity, quantity)
        quantity -= used
        loss = loss or (used > 0 and price < lot.price)
        if lot.quantity > used:
            left.append(lot._replace(quantity=lot.quantity - used))
    return left, loss


def walk(fills: Iterable[Fill]) -> Walk:
    lots: dict[str, list[Lot]] = {}
    losses = []
    bought: set[tuple[str, date]] = set()
    round_trips: dict[tuple[str, date, str], None] = {}
    for fill in fills:
        symbol, day = fill.instrument, fill.filled_at.astimezone(EXCHANGE_TIME).date()
        if fill.quantity > 0:
            bought.add((symbol, day))
            lots.setdefault(symbol, []).append(Lot(fill.quantity, fill.price, day))
            continue
        lots[symbol], loss = _sell(lots.get(symbol, []), -fill.quantity, fill.price)
        if loss:
            losses.append(LossSale(underlying=symbol, sold_on=day))
        if (symbol, day) in bought:
            round_trips[(symbol, day, fill.broker_order_id)] = None
    return Walk(lots, tuple(losses), tuple(day for _, day, _ in round_trips))
