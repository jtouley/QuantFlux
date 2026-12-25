"""Options as Alpaca writes them: orders of several legs, expiry, exercise, assignment.

Pure. The pages it follows are in docs/alpaca-paper.md. An entry that does not say all
it has to is named and not followed, as with splits.
"""

import re
from collections.abc import Iterator, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from quantflux_exec.alpaca_lots import Unread
from quantflux_exec.alpaca_shapes import OtherActivity, PlacedOrder
from quantflux_exec.broker import BrokerError, Fill, OptionEvent
from quantflux_exec.models import EXCHANGE_TIME, Order, key_underlying
from quantflux_exec.options import LAST_TRADE, occ, our_key, read_occ

# docs/non-trade-activities-for-option-events.
CLOSES: dict[str, OptionEvent] = {
    "OPEXP": "expiry",
    "OPEXC": "exercise",
    "OPASN": "assignment",
}
DELIVERS = "OPTRD"
# Each try walks every fill again. Past this many, the difference is only named.
HOURS_TRIED = 24
OPTION_ACTIVITIES = frozenset(CLOSES) | {DELIVERS}


def posted_at(activity_id: Any) -> datetime | None:
    """When an entry was posted, from the front of its ID: New York time, to the
    millisecond. None when that cannot be read."""
    digits = str(activity_id)[:17]
    if not re.fullmatch(r"[0-9]{17}", digits):
        return None
    try:
        at = datetime.strptime(digits + "000", "%Y%m%d%H%M%S%f")
    except ValueError:
        return None
    return at.replace(tzinfo=EXCHANGE_TIME)


def _at(item: OtherActivity) -> datetime:
    """After the last trade of its day, or when it was posted if that came before."""
    late = datetime.combine(item.date, LAST_TRADE, EXCHANGE_TIME)
    posted = posted_at(item.id)
    return posted if posted and posted.date() == item.date and posted < late else late


def _event_id(item: OtherActivity) -> str:
    """One name for both halves of an exercise or an assignment."""
    return f"{CLOSES[item.activity_type]}-{item.id}/{our_key(item.symbol)}"


def _closing(item: OtherActivity) -> Fill:
    kind, key = CLOSES[item.activity_type], our_key(item.symbol)
    return Fill(
        # Alpaca's examples give both entries of a pair one ID.
        fill_id=f"{item.id}/{key}",
        broker_order_id=_event_id(item),
        instrument=key,
        quantity=item.qty,
        price=Decimal(0),
        filled_at=_at(item),
        event=kind,
    )


def _delivery(item: OtherActivity, source: OtherActivity) -> Fill:
    """The shares, at what was paid for each. The `price` in one of Alpaca's own
    examples is not the strike, and its `net_amount` is."""
    kind = CLOSES[source.activity_type]
    return Fill(
        fill_id=f"{item.id}/{our_key(source.symbol)}/{item.symbol}",
        broker_order_id=_event_id(source),
        instrument=item.symbol,
        quantity=item.qty,
        price=abs(item.net_amount / item.qty),
        filled_at=_at(source),
        event=kind,
    )


def _belongs(
    item: OtherActivity, closed: Sequence[OtherActivity]
) -> OtherActivity | None:
    """The entry whose contracts moved these shares, if one fits exactly.

    By the stock, the day, the count and the strike: 100 shares for each contract, in
    for a call that is exercised or a put that is assigned, and out for the others.
    """
    for other in closed:
        root, option = read_occ(other.symbol)
        ours = other.activity_type == "OPEXC"
        into = 1 if (option.right == "call") == ours else -1
        fits = (
            root == item.symbol
            and other.date == item.date
            and item.qty == into * 100 * abs(other.qty)
            and item.net_amount == -option.strike * item.qty
        )
        if fits:
            return other
    return None


def _whole(item: OtherActivity) -> bool:
    """Whether an entry says all that is needed to follow it."""
    complete = item.status == "executed" and item.date is not None and item.qty
    if item.activity_type == DELIVERS:
        return bool(complete and item.net_amount and item.symbol)
    return bool(complete and read_occ(item.symbol or ""))


def option_events(
    items: Sequence[OtherActivity],
) -> tuple[tuple[Fill, ...], tuple[Unread, ...]]:
    """What options did by themselves, as fills, and what could not be followed."""
    fills, moved, unread = [], [], []
    whole = [item for item in items if _whole(item)]
    for item in items:
        if item not in whole and item.symbol:
            what = "Alpaca posted an entry about an option that does not say enough"
            at = None if item.date is None else _at(item)
            unread.append(Unread(our_key(item.symbol), what, at))
    closed = [item for item in whole if item.activity_type in CLOSES]
    # Each of these moves shares once.
    waiting = [item for item in closed if item.activity_type != "OPEXP"]
    for item in whole:
        if item.activity_type != DELIVERS:
            fills.append(_closing(item))
            continue
        found = _belongs(item, waiting)
        if found is None:
            what = "Alpaca posted shares from an option, and no option they came from"
            unread.append(Unread(item.symbol, what, _at(item)))
            continue
        waiting.remove(found)
        moved.append(_delivery(item, found))
    for item in waiting:
        root, _ = read_occ(item.symbol)
        what = "an option on it was exercised, and Alpaca posted no shares for that"
        unread.append(Unread(root, what, _at(item)))
    # Every option goes before the shares it moved.
    return (*fills, *moved), tuple(unread)


def by_day(fills: Sequence[Fill], name: str, day: date) -> Iterator[tuple[Fill, ...]]:
    """The same fills, with what options on one stock did that day at each hour it can
    have happened: at the day's start, then right after each trade in it.

    An option can be exercised during the day, and its shares sold before the close.
    """

    def that_day(fill: Fill) -> bool:
        at = fill.filled_at.astimezone(EXCHANGE_TIME)
        return key_underlying(fill.instrument) == name and at.date() == day

    start = datetime.combine(day, time(), EXCHANGE_TIME)
    # An order counts once, at its last fill.
    trades = {
        f.broker_order_id: f.filled_at for f in fills if that_day(f) and not f.event
    }
    hours = sorted(set(trades.values()))[:HOURS_TRIED]
    for at in (start, *hours):
        moved = [
            fill.model_copy(update={"filled_at": at})
            if fill.event and that_day(fill)
            else fill
            for fill in fills
        ]
        # An event comes after a trade of the same moment.
        yield tuple(sorted(moved, key=lambda f: (f.filled_at, f.event is not None)))


def ordered(order: PlacedOrder) -> dict[str, Decimal]:
    """Signed size of each part of an order of options, by our keys."""
    parts = order.legs if order.order_class == "mleg" else (order,)
    if not parts:
        raise BrokerError("Alpaca shows an order of several options without its legs")
    found: dict[str, Decimal] = {}
    for part in parts:
        if part.side not in ("buy", "sell") or part.qty is None:
            raise BrokerError("Alpaca shows an option order without a side or a size")
        shares = part.asset_class == "us_equity" and part.symbol
        if not shares and read_occ(part.symbol or "") is None:
            raise BrokerError("Alpaca shows an option order for an unknown contract")
        size = part.qty if part.side == "buy" else -part.qty
        key = our_key(part.symbol)
        found[key] = found.get(key, Decimal(0)) + size
    return found


def filled(order: PlacedOrder) -> Decimal:
    """How many contracts an order has filled, over all its legs."""
    parts = order.legs if order.order_class == "mleg" else (order,)
    return sum((part.filled_qty for part in parts or ()), Decimal(0))


def body(order: Order, client_order_id: str, plain: Any) -> dict[str, Any]:
    """An order of one or several options. All of them end with the day."""
    effect = "open" if order.purpose == "entry" else "close"
    legs = [
        {
            "symbol": occ(order.underlying, leg.option),
            "side": leg.side,
            "position_intent": f"{leg.side}_to_{effect}",
        }
        for leg in order.legs
    ]
    sent: dict[str, Any] = {
        "qty": plain(order.quantity),
        "type": order.order_type,
        "time_in_force": "day",
        "client_order_id": client_order_id,
    }
    if order.limit_price is not None:
        # reference/postorder: "In case of mleg ... A positive value indicates a debit",
        # a negative one a credit, as in our own orders.
        sent["limit_price"] = plain(order.limit_price)
    if len(legs) == 1:
        return sent | legs[0]
    ratios = [{"ratio_qty": plain(leg.ratio)} for leg in order.legs]
    pairs = zip(legs, ratios, strict=True)
    return sent | {
        "order_class": "mleg",
        "legs": [leg | ratio for leg, ratio in pairs],
    }
