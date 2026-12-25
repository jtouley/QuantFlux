"""What the ledger says happened: orders placed, exits and stop-outs.

Everything here comes from the append-only ledger, so a restarted gateway over
the same ledger reaches the same answer. A stop-out is recognised by its order,
never by its price: either the protective stop an entry carried, whose ID the
order record holds, or a stop order the proposal calls an exit.
"""

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import AwareDatetime

from quantflux_exec.broker import Adjustment, OptionEvent, timeline
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import (
    BrokerName,
    Frozen,
    Order,
    StopOut,
    key_multiplier,
    key_underlying,
)

STOP_TYPES = frozenset({"stop", "stop_limit"})


class PlacedOrder(Frozen):
    """An order record joined with the order its proposal holds."""

    proposal_id: str
    broker: BrokerName
    status: str
    broker_order_id: str | None  # None when the broker call failed
    stop_order_id: str | None
    recorded_at: AwareDatetime
    order: Order
    # The entry whose filled part this order guards, by proposal.
    follows: str | None = None
    # The stop this one took the place of, by broker order ID.
    moves: str | None = None


class LedgerFill(Frozen):
    fill_id: str
    broker: BrokerName
    broker_order_id: str
    instrument: str
    quantity: Decimal
    price: Decimal
    # A record from before fills carried a time uses the time it was recorded,
    # which is never earlier, so a wait measured from it is never shorter.
    filled_at: AwareDatetime
    recorded_at: AwareDatetime
    event: OptionEvent | None = None


class LedgerAdjustment(Adjustment):
    """A split, a name change or an owner's review, as the ledger holds it."""

    broker: BrokerName


class Exit(Frozen):
    """One fill that closed a position, in part or in full."""

    fill: LedgerFill
    # The average price the closed position was opened at. None when the ledger
    # does not hold the opening.
    cost: Decimal | None


def placed_orders(ledger: Ledger) -> tuple[PlacedOrder, ...]:
    """Every order record once. The gateway and a recovery can both record one order."""
    placed = []
    seen = set()
    for event in ledger.events("order"):
        payload = event["payload"]
        place = (payload["broker"], payload.get("broker_order_id"))
        if place[1] is not None and place in seen:
            continue
        seen.add(place)
        proposal = ledger.read("proposal", payload["proposal_id"])
        if proposal is None:
            raise ValueError(f"Order record {event['id']} has no proposal")
        placed.append(
            PlacedOrder(
                proposal_id=payload["proposal_id"],
                broker=payload["broker"],
                status=payload["status"],
                broker_order_id=payload.get("broker_order_id"),
                stop_order_id=payload.get("stop_order_id"),
                recorded_at=event["at"],
                order=Order.model_validate(proposal["payload"]["order"]),
                follows=proposal["payload"].get("follows"),
                moves=proposal["payload"].get("moves"),
            )
        )
    return tuple(placed)


def moved_stops(
    orders: Iterable[PlacedOrder], statuses: Mapping[str, str] | None = None
) -> dict[str, PlacedOrder]:
    """The order that took each moved stop's place, by the old stop's ID.

    `statuses` are the broker's own, by order ID. A broker can turn a move down after it
    has answered: it took place once the old stop ended and the new one was not refused.
    """
    known = statuses or {}
    found = {}
    for item in orders:
        if item.moves is None or item.broker_order_id is None:
            continue
        new = known.get(item.broker_order_id, item.status)
        old = known.get(item.moves, "cancelled")
        if new != "rejected" and old == "cancelled":
            found[item.moves] = item
    return found


def where_moved(stop_id: str, moved: dict[str, PlacedOrder]) -> list[str]:
    """A stop's ID, then the IDs it went on under, the last one last."""
    chain = [stop_id]
    while chain[-1] in moved:
        chain.append(moved[chain[-1]].broker_order_id)
    return chain


def _ledger_fill(event: dict[str, Any]) -> LedgerFill:
    payload = event["payload"]
    return LedgerFill(
        fill_id=payload["fill_id"],
        broker=payload["broker"],
        broker_order_id=payload["broker_order_id"],
        instrument=payload["instrument"],
        quantity=payload["quantity"],
        price=payload["price"],
        filled_at=payload.get("filled_at", event["at"]),
        recorded_at=event["at"],
        event=payload.get("event"),
    )


def recorded_fills(ledger: Ledger) -> tuple[LedgerFill, ...]:
    """Every fill once, in the order each broker reported them.

    The gateway and the reconcile command both record fills, so two records of
    one fill can exist. The first stands.
    """
    fills: dict[tuple[str, str], LedgerFill] = {}
    for event in ledger.events("fill"):
        fill = _ledger_fill(event)
        fills.setdefault((fill.broker, fill.fill_id), fill)
    return tuple(fills.values())


def recorded_adjustments(ledger: Ledger) -> tuple[LedgerAdjustment, ...]:
    """Every adjustment that stands, by when it took effect.

    The broker can take one back. A record of that follows the first, and the last
    record of an adjustment says whether it stands.
    """
    found: dict[tuple[str, str], LedgerAdjustment] = {}
    for event in ledger.events("adjustment"):
        payload = dict(event["payload"])
        payload.pop("reason", None)
        withdrawn = payload.pop("withdrawn", False)
        change = LedgerAdjustment.model_validate(payload)
        found.pop((change.broker, change.adjustment_id), None)
        if not withdrawn:
            found[(change.broker, change.adjustment_id)] = change
    return tuple(sorted(found.values(), key=lambda change: change.at))


Book = dict[tuple[str, str], tuple[Decimal, Decimal]]


def _adjust(book: Book, change: LedgerAdjustment) -> None:
    """Carry a position through a change, its average cost with it."""
    source = (change.broker, change.from_instrument)
    target = (change.broker, change.to_instrument)
    if change.kind == "review":
        size = change.added * key_multiplier(change.to_instrument)
        each = change.cost_basis / size if size else Decimal(0)
        book[target] = (change.added, each)
        return
    held, average = book.get(source, (Decimal(0), Decimal(0)))
    if held == change.removed:
        book.pop(source, None)
        book[target] = (change.added, average * change.removed / change.added)


def _closing_ids(orders: Iterable[PlacedOrder]) -> set[tuple[str, str]]:
    """Orders that can only close: exits, flattens and protective stops."""
    ids = set()
    for placed in orders:
        if placed.stop_order_id is not None:
            ids.add((placed.broker, placed.stop_order_id))
        if placed.broker_order_id is not None and placed.order.purpose != "entry":
            ids.add((placed.broker, placed.broker_order_id))
    return ids


def _position_after(
    held: Decimal, average: Decimal, fill: LedgerFill, only_closes: bool
) -> tuple[Decimal, Decimal]:
    """Quantity and average cost once a fill is applied to a position."""
    after = held + fill.quantity
    against = held * fill.quantity < 0
    if against and abs(fill.quantity) <= abs(held):
        return after, average
    if only_closes:
        # It closed something the ledger never saw opened. It opens nothing.
        return (Decimal(0) if against else held), average
    if against:
        return after, fill.price
    return after, (held * average + fill.quantity * fill.price) / after


def exits(
    orders: Iterable[PlacedOrder],
    fills: Iterable[LedgerFill],
    adjustments: Iterable[LedgerAdjustment] = (),
) -> tuple[Exit, ...]:
    """Every fill that closed something, at the average cost of what it closed.

    A fill is an exit when its order can only close, or when it runs against
    the position earlier fills built, whatever its order was called.
    """
    closing = _closing_ids(orders)
    book: Book = {}
    found = []
    for fill in timeline(fills, adjustments):
        if isinstance(fill, LedgerAdjustment):
            _adjust(book, fill)
            continue
        place = (fill.broker, fill.instrument)
        held, average = book.get(place, (Decimal(0), Decimal(0)))
        only_closes = (fill.broker, fill.broker_order_id) in closing
        against = held * fill.quantity < 0
        if against or only_closes:
            known = against and abs(fill.quantity) <= abs(held)
            found.append(Exit(fill=fill, cost=average if known else None))
        book[place] = _position_after(held, average, fill, only_closes)
    return tuple(found)


def last_exits(
    closed: Iterable[Exit], adjustments: Iterable[LedgerAdjustment] = ()
) -> dict[str, datetime]:
    """When each underlying was last exited, its options and shorts included."""
    latest: dict[str, datetime] = {}
    for item in closed:
        name = key_underlying(item.fill.instrument)
        latest[name] = max(latest.get(name, item.fill.filled_at), item.fill.filled_at)
    for change in adjustments:  # an exit under the old name is one under the new
        if change.from_instrument in latest:
            old = latest[change.from_instrument]
            latest[change.to_instrument] = max(
                latest.get(change.to_instrument, old), old
            )
    return latest


def _average_price(fills: Iterable[LedgerFill]) -> Decimal | None:
    lots = [(abs(fill.quantity), fill.price) for fill in fills]
    if not lots:
        return None
    return sum(size * price for size, price in lots) / sum(size for size, _ in lots)


def _cost_at(
    cost: Decimal | None,
    entered: Iterable[LedgerFill],
    left: LedgerFill,
    adjustments: Iterable[LedgerAdjustment],
) -> Decimal | None:
    """An entry's price in the shares its stop sold. None once a review came between."""
    entered = list(entered)
    if cost is None or not entered:
        return None
    instrument, since = entered[-1].instrument, entered[-1].filled_at
    for change in adjustments:
        between = since < change.at <= left.filled_at
        if not between or change.from_instrument != instrument:
            continue
        if change.kind == "review" or change.broker != left.broker:
            return None
        cost = cost * change.removed / change.added
        instrument = change.to_instrument
    return cost


def _realised(closed: Iterable[Exit]) -> Decimal | None:
    total = Decimal(0)
    for item in closed:
        if item.cost is None:
            return None
        fill = item.fill
        gain = -fill.quantity * (fill.price - item.cost)
        total += gain * key_multiplier(fill.instrument)
    return total


def _name_since(
    symbol: str, at: datetime, adjustments: Iterable[LedgerAdjustment]
) -> str:
    """What a stock is called now, if its name changed after `at`."""
    for change in adjustments:
        if change.at > at and change.from_instrument == symbol:
            symbol = change.to_instrument
    return symbol


def stop_outs(
    orders: Iterable[PlacedOrder],
    fills: Iterable[LedgerFill],
    closed: Iterable[Exit],
    adjustments: Sequence[LedgerAdjustment] = (),
) -> tuple[StopOut, ...]:
    """Every stop that closed a position, oldest first, one per stop order.

    Partial fills of one stop are one stop-out, dated by the last of them. An
    entry's own stop is judged against that entry's fill price; a stop placed
    later as an exit, against the average cost of the position it closed.
    """
    by_order: dict[tuple[str, str], list[LedgerFill]] = {}
    for fill in fills:
        by_order.setdefault((fill.broker, fill.broker_order_id), []).append(fill)
    closed_by: dict[tuple[str, str], list[Exit]] = {}
    for item in closed:
        place = (item.fill.broker, item.fill.broker_order_id)
        closed_by.setdefault(place, []).append(item)

    orders = tuple(orders)
    moved = moved_stops(orders)

    def stopped_by(broker: str, order_id: str) -> list[Exit]:
        """Under every ID a stop has had: one that moves goes on under a new one."""
        ids = where_moved(order_id, moved)
        return [item for key in ids for item in closed_by.get((broker, key), [])]

    found = []
    for placed in orders:
        stops = []
        entry = (placed.broker, placed.broker_order_id)
        if placed.stop_order_id is not None:
            entered = by_order.get(entry, [])
            cost = _average_price(entered)
            stopped = stopped_by(placed.broker, placed.stop_order_id)
            stops.append(
                [
                    item.model_copy(
                        update={"cost": _cost_at(cost, entered, item.fill, adjustments)}
                    )
                    for item in stopped
                ]
            )
        # A moved stop was counted with the one it took the place of.
        alone = placed.moves is None and placed.broker_order_id is not None
        a_stop = placed.order.order_type in STOP_TYPES
        if placed.order.purpose != "entry" and a_stop and alone:
            stops.append(stopped_by(*entry))
        for stop in filter(None, stops):
            at = max(item.fill.filled_at for item in stop)
            name = _name_since(
                key_underlying(stop[-1].fill.instrument), at, adjustments
            )
            found.append(StopOut(underlying=name, at=at, realised=_realised(stop)))
    return tuple(sorted(found, key=lambda stop: stop.at))
