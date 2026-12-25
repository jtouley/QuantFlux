"""Compare our order log with the broker's own order history.

`reconcile` is a pure function over both sides. It answers which orders match,
which the broker holds that we never placed, which we placed that the broker
does not hold, and where a quantity or a price differs. Every finding stays open
until the owner acknowledges it: a later clean run does not clear it, and an
acknowledged finding that comes back unchanged does not reopen.

Text from a broker is data. Findings carry it only as JSON strings.
"""

import json
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, NamedTuple

from pydantic import AwareDatetime

from quantflux_exec.broker import (
    Broker,
    Fill,
    OrderHistory,
    OrderRecord,
    filled_quantities,
    timeline,
)
from quantflux_exec.history import (
    LedgerAdjustment,
    LedgerFill,
    PlacedOrder,
    moved_stops,
    placed_orders,
    recorded_adjustments,
    recorded_fills,
    where_moved,
)
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import (
    BrokerName,
    Frozen,
    ReconciliationState,
    order_quantities,
)

# How long an order sent without an answer may take to show at the broker.
SETTLE_AFTER = timedelta(minutes=2)

FindingKind = Literal[
    "unknown_to_us",
    "missing_at_broker",
    "quantity_mismatch",
    "price_mismatch",
    "unrecorded",
]


class Finding(Frozen):
    """One disagreement. The same disagreement on another day is equal to it."""

    kind: FindingKind
    broker: BrokerName
    broker_order_id: str
    what: str
    ledger: str | None
    at_broker: str | None


class Reconciliation(Frozen):
    as_of: AwareDatetime
    matched: tuple[str, ...]
    findings: tuple[Finding, ...]


class LedgerSide(Frozen):
    orders: tuple[PlacedOrder, ...]
    fills: tuple[LedgerFill, ...]
    # Proposals sent to a broker, a call that failed or never returned included.
    sent: frozenset[str]
    changes: tuple[LedgerAdjustment, ...] = ()
    # The stops that proposals sent to a broker were to move, by proposal.
    moving: dict[str, str] = {}


class BrokerSide(Frozen):
    orders: tuple[OrderRecord, ...]
    fills: tuple[Fill, ...]


class _Expected(NamedTuple):
    """What the ledger says one broker order must look like."""

    quantities: dict[str, Decimal]
    limit_price: Decimal | None
    stop_price: Decimal | None
    must_exist: bool
    # For an entry's own stop: whether its position still needs it to rest.
    rests: bool | None = None


class _Step(NamedTuple):
    """Shares gained or lost at once. By no order when a split did it."""

    order_id: str | None
    quantity: Decimal
    at: datetime
    # What is held from here on, once the owner has accepted a position. It takes the
    # place of a sum that nobody could follow.
    holds: Decimal | None = None
    # New shares for each old one, on a split.
    ratio: Decimal = Decimal(1)


class _Difference(NamedTuple):
    broker_order_id: str
    kind: FindingKind
    what: str
    ledger: str | None
    at_broker: str | None


def _number(value: Decimal | None) -> str | None:
    return None if value is None else f"{value.normalize():f}"


def _amounts(quantities: Mapping[str, Decimal]) -> dict[str, str | None]:
    return {key: _number(quantities[key]) for key in sorted(quantities)}


def _text(quantities: Mapping[str, Decimal]) -> str:
    return json.dumps(_amounts(quantities))


def _stop_after(
    stop: Decimal,
    entry_id: str,
    stop_ids: Sequence[str],
    steps: Sequence[_Step],
    since: datetime | None = None,
) -> tuple[Decimal, bool | None]:
    """The size an entry's own stop must have, and whether it must still rest.

    It starts at the whole entry and shrinks to the position as exits fill, never
    back up. It is done when the position closes, at the size it had until then.
    Whether it rests is None once it has filled itself, in part or in full.

    `since` is when the stop was last sent anew, at the size `stop`: what came before
    is in that size already.
    """
    entered = [at for at, step in enumerate(steps) if step.order_id == entry_id]
    if not entered:
        return stop, False
    held = Decimal(0)
    for at, step in enumerate(steps):
        if step.order_id in stop_ids:
            return stop, None
        held = held + step.quantity if step.holds is None else step.holds
        if at < entered[-1]:
            continue
        if held * stop >= 0:
            return stop, False
        if since is None or step.at > since:
            stop = min(stop, -held, key=abs)
    return stop, True


class _Path:
    """All that moved one position, whatever names it had."""

    def __init__(self) -> None:
        self.steps: list[_Step] = []

    def held(self) -> Decimal:
        held = Decimal(0)
        for step in self.steps:
            held = held + step.quantity if step.holds is None else step.holds
        return held


def _go_on(paths: dict[str, _Path], change: LedgerAdjustment) -> None:
    """Take a position over to the name a change gives it, with what is held there."""
    path = paths.pop(change.from_instrument, None) or _Path()
    other = paths.get(change.to_instrument)
    if other is not None and other.held():
        path.steps = sorted([*other.steps, *path.steps], key=lambda step: step.at)
        other.steps = path.steps  # one position from here on, whoever asks
    paths[change.to_instrument] = path
    holds = change.added if change.kind == "review" else None
    size = change.added - change.removed
    ratio = change.added / change.removed if change.removed else Decimal(1)
    path.steps.append(_Step(None, size, change.at, holds, ratio))


def _steps(
    entry_id: str, fills: Iterable[LedgerFill], changes: Iterable[LedgerAdjustment]
) -> list[_Step]:
    """All that moved the position an entry opened: fills, splits and name changes.

    A position goes on under its new name, and shares already held there join it. The
    old name can later belong to another company, whose trades are not its.
    """
    paths: dict[str, _Path] = {}
    ours: _Path | None = None
    for item in timeline(fills, changes):
        if isinstance(item, LedgerFill):
            path = paths.setdefault(item.instrument, _Path())
            step = _Step(item.broker_order_id, item.quantity, item.filled_at)
            path.steps.append(step)
            if item.broker_order_id == entry_id:
                ours = path
        else:
            _go_on(paths, item)
    return [] if ours is None else ours.steps


def _in_last_shares(steps: Sequence[_Step]) -> list[_Step]:
    """The same steps in the shares after the last split: multiplied, so exact."""
    found, later = [], Decimal(1)
    for step in reversed(steps):
        if step.order_id is None:
            later *= step.ratio
        else:
            size = step.quantity * later
            found.append(_Step(step.order_id, size, step.at))
    return found[::-1]


def _until_done(
    steps: Sequence[_Step], entry_id: str, stop_ids: Sequence[str]
) -> list[_Step]:
    """The steps while an entry's stop could rest. A split after that is not its own."""
    held, entered = Decimal(0), False
    for at, step in enumerate(steps, start=1):
        held += step.quantity
        entered = entered or step.order_id == entry_id
        if step.order_id in stop_ids or (entered and held == 0):
            return list(steps[:at])
    return list(steps)


def _expected_stop(
    item: PlacedOrder,
    split: Decimal,
    settled: bool,
    fills: Iterable[LedgerFill],
    changes: Iterable[LedgerAdjustment],
    stop_ids: Sequence[str],
    last: PlacedOrder | None,
) -> _Expected:
    """An entry's own stop, after the exits the ledger recorded.

    `stop_ids` are the IDs it has had: a stop that is moved goes on under a new one.
    `last` is the order that moved it last, for the shares that were left then.
    """
    ((key, quantity),) = order_quantities(item.order).items()
    size, since = -quantity, None
    if last is not None:
        ((key, size),) = order_quantities(last.order).items()
        since = last.recorded_at
    steps = _steps(item.broker_order_id, fills, changes)
    if split != 1:
        lived = _until_done(steps, item.broker_order_id, stop_ids)
        steps = _in_last_shares(lived)
    size, rests = _stop_after(
        size * split, item.broker_order_id, stop_ids, steps, since
    )
    return _Expected(
        {key: size / split}, None, item.order.attached_stop, settled, rests
    )


def _moved(
    stop: _Expected, chain: Sequence[str], moved: Mapping[str, PlacedOrder]
) -> dict[str, _Expected]:
    """What an entry's stop must look like under each ID it has had.

    Only the last may rest. Each of the others ended for the size the next one took.
    """
    found, price = {}, stop.stop_price
    for order_id in chain[:-1]:
        after = moved[order_id].order
        found[order_id] = stop._replace(
            quantities=order_quantities(after), stop_price=price, rests=False
        )
        price = after.stop_price
    return found | {chain[-1]: stop._replace(stop_price=price)}


def _expected_stops(
    item: PlacedOrder,
    guarded: bool,
    settled: bool,
    records: Mapping[str, OrderRecord],
    fills: Sequence[LedgerFill],
    changes: Sequence[LedgerAdjustment],
    moved: Mapping[str, PlacedOrder],
) -> dict[str, _Expected]:
    """An entry's own stop, under each ID it has had.

    `guarded` says that the entry filled in part and an order of its own guards that.
    """
    entry = records.get(item.broker_order_id)
    entered = entry is not None and entry.status == "filled"
    chain = where_moved(item.stop_order_id, moved)
    last = moved[chain[-2]] if len(chain) > 1 else None
    held = records.get(item.stop_order_id)
    split = Decimal(1) if held is None else held.split
    stop = _expected_stop(item, split, settled and entered, fills, changes, chain, last)
    if guarded:
        sizes = order_quantities(item.order)
        whole = {key: -quantity for key, quantity in sizes.items()}
        stop = stop._replace(quantities=whole, must_exist=False, rests=False)
    return _moved(stop, chain, moved)


def _expected(
    placed: Iterable[PlacedOrder],
    records: Mapping[str, OrderRecord],
    fills: Sequence[LedgerFill],
    as_of: datetime,
    changes: Sequence[LedgerAdjustment],
) -> dict[str, _Expected]:
    """The broker orders one broker must hold, by broker order ID.

    An order recorded after the broker was read is not missing yet. A protective
    stop must exist only once its entry has filled, and a refused order may be
    one the broker never kept.
    """
    expected = {}
    placed = tuple(placed)
    followed = {item.follows for item in placed if item.broker_order_id is not None}
    moved = moved_stops(placed, {key: item.status for key, item in records.items()})
    for item in placed:
        settled = item.recorded_at <= as_of
        if item.broker_order_id is not None and item.broker_order_id not in expected:
            expected[item.broker_order_id] = _Expected(
                order_quantities(item.order),
                item.order.limit_price,
                item.order.stop_price,
                settled and item.status != "rejected",
            )
        if item.stop_order_id is not None:
            guarded = item.proposal_id in followed
            expected |= _expected_stops(
                item, guarded, settled, records, fills, changes, moved
            )
    return expected


def _order_differences(
    expected: _Expected, record: OrderRecord, filled: Mapping[str, Decimal]
) -> Iterator[_Difference]:
    """Where an order the broker holds differs from the one we sent."""
    order_id = record.broker_order_id
    ours, ordered = _text(expected.quantities), _text(record.quantities)
    if ordered != ours:
        yield _Difference(order_id, "quantity_mismatch", "ordered", ours, ordered)
    if expected.rests is not None and expected.rests != (record.status == "open"):
        need, status = "open" if expected.rests else "closed", record.status
        yield _Difference(order_id, "quantity_mismatch", "resting", need, status)
    over = any(
        abs(quantity) > abs(expected.quantities.get(key, Decimal(0)))
        for key, quantity in filled.items()
    )
    short = record.status == "filled" and _text(filled) != ours
    if over or short:
        text = _text(filled)
        yield _Difference(order_id, "quantity_mismatch", "filled", ours, text)
    for what in ("limit_price", "stop_price"):
        sent, held = getattr(expected, what), getattr(record, what)
        if sent != held:
            prices = _number(sent), _number(held)
            yield _Difference(order_id, "price_mismatch", what, *prices)


def _describe(record: OrderRecord, filled: Mapping[str, Decimal]) -> str:
    """Everything about an order that matters, so that a change is a new finding."""
    return json.dumps(
        {
            "status": record.status,
            "ordered": _amounts(record.quantities),
            "filled": _amounts(filled),
            "limit_price": _number(record.limit_price),
            "stop_price": _number(record.stop_price),
        }
    )


def _placed_differences(
    order_id: str,
    ours: _Expected,
    record: OrderRecord | None,
    filled: Mapping[str, Decimal],
) -> Iterator[_Difference]:
    """What is wrong with one order the ledger says we sent."""
    if record is not None:
        yield from _order_differences(ours, record, filled)
    elif ours.must_exist:
        text = _text(ours.quantities)
        yield _Difference(order_id, "missing_at_broker", "order", text, None)


def _unplaced(
    record: OrderRecord, sent: frozenset[str], filled: Mapping[str, Decimal]
) -> _Difference:
    """An order the broker holds and no order record of ours names.

    With one of our proposal IDs on it, we sent it and lost the answer.
    """
    order_id, text = record.broker_order_id, _describe(record, filled)
    if record.client_order_id in sent:
        ours = f"proposal {record.client_order_id}"
        return _Difference(order_id, "unrecorded", "order", ours, text)
    return _Difference(order_id, "unknown_to_us", "order", None, text)


def _compare_orders(
    placed: Iterable[PlacedOrder],
    recorded: Iterable[LedgerFill],
    ledger: LedgerSide,
    broker: BrokerSide,
    as_of: datetime,
    changes: Sequence[LedgerAdjustment],
) -> tuple[list[str], list[_Difference]]:
    """The order IDs both sides hold, and every difference between the orders."""
    records = {record.broker_order_id: record for record in broker.orders}
    # In the broker's order, and only fills that both sides know: an exit we did
    # not record explains no smaller stop.
    ours_by_id = {fill.fill_id: fill for fill in recorded}
    fills = [
        ours_by_id[fill.fill_id] for fill in broker.fills if fill.fill_id in ours_by_id
    ]
    expected = _expected(placed, records, fills, as_of, changes)
    # A move whose record is missing explains why its old stop ended.
    for order_id, record in records.items():
        old = ledger.moving.get(record.client_order_id)
        if order_id not in expected and old in expected:
            expected[old] = expected[old]._replace(rests=None)
    differences: list[_Difference] = []
    for order_id, ours in expected.items():
        record = records.get(order_id)
        filled = filled_quantities(broker.fills, order_id)
        if record is not None and record.split != 1:
            # In the shares it was sent for, as everything else about the order.
            filled = {key: total / record.split for key, total in filled.items()}
        differences += _placed_differences(order_id, ours, record, filled)
    differences += [
        _unplaced(record, ledger.sent, filled_quantities(broker.fills, order_id))
        for order_id, record in records.items()
        if order_id not in expected
    ]
    return [order_id for order_id in expected if order_id in records], differences


def _fill_differences(
    one: LedgerFill | None, other: Fill | None, as_of: datetime
) -> Iterator[_Difference]:
    """Where one fill differs, by the ledger's record and by the broker's."""
    ours = None if one is None else _text({one.instrument: one.quantity})
    theirs = None if other is None else _text({other.instrument: other.quantity})
    fill = one or other
    order_id, what = fill.broker_order_id, f"fill {fill.fill_id}"
    if one is None:
        yield _Difference(order_id, "unrecorded", what, ours, theirs)
    elif other is None:
        if one.recorded_at <= as_of:
            yield _Difference(order_id, "missing_at_broker", what, ours, theirs)
    else:
        if ours != theirs:
            yield _Difference(order_id, "quantity_mismatch", what, ours, theirs)
        if one.price != other.price:
            prices = _number(one.price), _number(other.price)
            yield _Difference(order_id, "price_mismatch", what, *prices)


def _compare_fills(
    recorded: Iterable[LedgerFill], broker: BrokerSide, as_of: datetime
) -> list[_Difference]:
    ours = {fill.fill_id: fill for fill in recorded}
    theirs = {fill.fill_id: fill for fill in broker.fills}
    return [
        difference
        for fill_id in sorted(ours.keys() | theirs.keys())
        for difference in _fill_differences(
            ours.get(fill_id), theirs.get(fill_id), as_of
        )
    ]


def reconcile(
    ledger: LedgerSide, brokers: Mapping[BrokerName, BrokerSide], as_of: datetime
) -> Reconciliation:
    """Compare both sides. A broker the ledger used but `brokers` lacks holds nothing.

    `as_of` is when the brokers were read. Only what the ledger recorded by then
    can be missing at a broker.
    """
    names = {item.broker for item in (*ledger.orders, *ledger.fills)} | set(brokers)
    empty = BrokerSide(orders=(), fills=())
    matched, findings = [], []
    for name in sorted(names):
        side = brokers.get(name, empty)
        placed = [order for order in ledger.orders if order.broker == name]
        recorded = [fill for fill in ledger.fills if fill.broker == name]
        changes = [change for change in ledger.changes if change.broker == name]
        held, found = _compare_orders(placed, recorded, ledger, side, as_of, changes)
        found += _compare_fills(recorded, side, as_of)
        differing = {difference.broker_order_id for difference in found}
        matched += [order_id for order_id in held if order_id not in differing]
        findings += [
            Finding(broker=name, **difference._asdict()) for difference in found
        ]
    return Reconciliation(as_of=as_of, matched=tuple(matched), findings=tuple(findings))


def record_fills(
    ledger: Ledger,
    executions: Mapping[BrokerName, Iterable[Fill]],
    clock: Callable[[], datetime],
) -> int:
    """Record every broker fill the ledger lacks, resting and stop fills included.

    A fill on an order this gateway never placed is recorded with no proposal.
    Reconciliation reports its order as unknown to us.
    """
    recorded = {event["payload"]["fill_id"] for event in ledger.events("fill")}
    proposals = {}
    for event in ledger.events("order"):
        payload = event["payload"]
        for key in ("broker_order_id", "stop_order_id"):
            if payload.get(key):
                proposals[payload[key]] = payload["proposal_id"]
    added = 0
    for name, fills in sorted(executions.items()):
        for fill in fills:
            if fill.fill_id in recorded:
                continue
            payload = {
                "proposal_id": proposals.get(fill.broker_order_id),
                "broker": name,
            }
            ledger.append("fill", payload | fill.model_dump(mode="json"), clock())
            added += 1
    return added


def unsettled(ledger: Ledger) -> dict[str, datetime]:
    """Proposals sent to a broker whose fate nobody knows, and when they were sent.

    The gateway writes an intent before it sends, so a crash, a timeout and an error
    all leave one without an outcome. A reconciliation settles it once the order has
    had time to show: by then the broker's history either holds it, which is a
    finding, or does not.
    """
    known = {
        event["payload"]["proposal_id"]
        for event in ledger.events("order")
        if event["payload"]["status"] != "error"
    }
    runs = [
        datetime.fromisoformat(run["at"]) for run in ledger.events("reconciliation")
    ]
    last_run = max(runs, default=None)
    sent = {}
    for kind in ("intent", "order"):  # an error is recorded after the send
        for event in ledger.events(kind):
            at = datetime.fromisoformat(event["at"])
            sent[event["payload"]["proposal_id"]] = at
    return {
        proposal_id: at
        for proposal_id, at in sent.items()
        if proposal_id not in known
        and (last_run is None or last_run < at + SETTLE_AFTER)
    }


def recover_orders(
    ledger: Ledger,
    brokers: Mapping[BrokerName, Broker],
    clock: Callable[[], datetime],
    after: timedelta = SETTLE_AFTER,
) -> int:
    """Look for orders whose answer was lost, and record the ones a broker holds.

    Nothing is sent. An order sent less than `after` ago is left alone: another process
    may still be about to record it.
    """
    found = 0
    for proposal_id, at in unsettled(ledger).items():
        if clock() < at + after:
            continue
        for name, broker in sorted(brokers.items()):
            result = broker.find(proposal_id)
            if result is None:
                continue
            proposal = ledger.read("proposal", proposal_id)["payload"]
            order = proposal["order"]
            payload = {
                "proposal_id": proposal_id,
                "broker": name,
                "source": order["source"],
                "strategy_id": order["strategy_id"],
                "status": result.status,
                "broker_order_id": result.broker_order_id,
                "stop_order_id": result.stop_order_id,
                "recovered": True,
            }
            links = ("follows", "moves")
            payload |= {key: proposal[key] for key in links if key in proposal}
            ledger.append("order", payload, clock())
            found += 1
    return found


def record_adjustments(
    ledger: Ledger,
    brokers: Mapping[BrokerName, Broker],
    clock: Callable[[], datetime],
) -> int:
    """Record each split and name change the ledger lacks, and each one taken back.

    Only of stocks whose position follows from them. The first record of one that was
    taken back stays: another, marked withdrawn, comes after it.
    """
    added = 0
    for name, broker in sorted(brokers.items()):
        shown, undecided = broker.adjustments()
        ours = {
            change.adjustment_id: change
            for change in recorded_adjustments(ledger)
            if change.broker == name
            and change.kind != "review"
            and not {change.from_instrument, change.to_instrument} & undecided
        }
        theirs = {change.adjustment_id: change for change in shown}
        for key in sorted(ours.keys() ^ theirs.keys()):
            change = theirs.get(key) or ours[key]
            payload = change.model_dump(mode="json") | {"broker": name}
            if key in ours:
                payload["withdrawn"] = True
            ledger.append("adjustment", payload, clock())
            added += 1
    return added


def run_reconciliation(
    ledger: Ledger,
    brokers: Mapping[BrokerName, OrderHistory],
    as_of: datetime,
    clock: Callable[[], datetime],
) -> tuple[str, Reconciliation]:
    """Record the fills the ledger lacks, compare both sides, and append the result.

    `as_of` is a time before the brokers were read. The ledger is read after them,
    so an order recorded since `as_of` is left for the next run. An order still on
    its way to its ledger record shows as unrecorded: run this when none is being
    placed. Orders are read before fills, so an order the broker calls filled has
    its fills.
    """
    sides = {
        name: BrokerSide(orders=broker.order_history(), fills=broker.executions())
        for name, broker in sorted(brokers.items())
    }
    record_fills(ledger, {name: side.fills for name, side in sides.items()}, clock)
    ours = LedgerSide(
        orders=placed_orders(ledger),
        fills=recorded_fills(ledger),
        sent=frozenset(
            event["payload"]["proposal_id"] for event in ledger.events("intent")
        ),
        changes=recorded_adjustments(ledger),
        moving={
            event["id"]: event["payload"]["moves"]
            for event in ledger.events("proposal")
            if "moves" in event["payload"]
        },
    )
    result = reconcile(ours, sides, as_of)
    event_id = ledger.append("reconciliation", result.model_dump(mode="json"), as_of)
    return event_id, result


def _finding_keys(event: Mapping[str, Any]) -> set[str]:
    return {
        json.dumps(finding, sort_keys=True) for finding in event["payload"]["findings"]
    }


def _acknowledged(ledger: Ledger) -> set[str]:
    """Findings the owner has reviewed, from the reconciliations each one names."""
    reviewed: set[str] = set()
    for event in ledger.events("reconciliation_ack"):
        named = ledger.read("reconciliation", event["payload"]["reconciliation_id"])
        if named is not None:
            reviewed |= _finding_keys(named)
    return reviewed


def reconciliation_state(ledger: Ledger) -> ReconciliationState:
    reviewed = _acknowledged(ledger)
    runs = list(ledger.events("reconciliation"))
    firsts = [next(ledger.events(kind), None) for kind in ("intent", "order", "fill")]
    started = [datetime.fromisoformat(first["at"]) for first in firsts if first]
    waiting = [run["id"] for run in runs if _finding_keys(run) - reviewed]
    return ReconciliationState(
        unacknowledged=tuple(waiting),
        last_run_at=runs[-1]["at"] if runs else None,
        first_activity_at=min(started, default=None),
    )


def acknowledge(
    ledger: Ledger, reconciliation_id: str, reason: str, now: datetime
) -> str:
    """Record that the owner reviewed one reconciliation's findings."""
    if not reason.strip():
        raise ValueError("Acknowledging a reconciliation needs a reason")
    if ledger.read("reconciliation", reconciliation_id) is None:
        raise ValueError("Unknown reconciliation")
    if reconciliation_id not in reconciliation_state(ledger).unacknowledged:
        raise ValueError("That reconciliation has nothing left to acknowledge")
    return ledger.append(
        "reconciliation_ack",
        {"reconciliation_id": reconciliation_id, "reason": reason},
        now,
    )
