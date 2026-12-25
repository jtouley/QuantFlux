"""The broker interface the gateway routes to, and a simulated broker.

No live adapter exists yet; `alpaca.py` trades a paper account. The simulator
fills marketable orders at the quote so the gate, ledger and confirmation flow can
be exercised without a broker.
Resting limit and stop orders fill when `set_quote` moves the price through
them. An entry's attached stop rests at the simulator as a protective order
once the entry fills, shrinks with its position and is cancelled when that is
closed. No closing order opens a position: one that no longer fits is cancelled.

A broker also remembers every order it was sent, whoever sent it. The simulator
keeps that memory in a file of its own, so that reconciliation, which runs in
another process, compares our ledger with something we did not write into it.
"""

import json
import os
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Protocol
from uuid import uuid4

from pydantic import AwareDatetime

from quantflux_exec import options
from quantflux_exec.models import (
    EXCHANGE_TIME,
    Borrow,
    BrokerName,
    Frozen,
    Leg,
    LossSale,
    OpenOrder,
    OptionContract,
    Order,
    Position,
    Quote,
    instrument_key,
    key_multiplier,
    order_quantities,
)

SIM_SHORT_MAINTENANCE = Decimal("0.30")
# Where simulator runs keep their order history, under the lake.
SIM_HISTORY = "sim-broker"


class BrokerError(RuntimeError):
    """A broker could not be read, or its answer cannot be trusted.

    Its text is ours. It never repeats what the broker sent, which can hold an
    account number, and never names a key. After a submit it means that nobody
    knows whether the order exists.
    """

    # Protective stops the broker was asked to cancel first, by broker order ID.
    stops_cancelled: tuple[str, ...] = ()


class OrderRefused(BrokerError):
    """The order was not placed, and is known not to exist at the broker."""


OptionEvent = Literal["expiry", "exercise", "assignment"]
OrderStatus = Literal["open", "filled", "rejected", "cancelled"]


class Fill(Frozen):
    fill_id: str
    broker_order_id: str
    instrument: str
    quantity: Decimal
    price: Decimal
    filled_at: AwareDatetime
    # Set when no order made it. An option that expires, or is exercised by us or by
    # whoever bought it, is closed at nothing, and the shares change hands at the
    # strike. So cash, lots and what is held come out as they do at the broker.
    event: OptionEvent | None = None


class BrokerOrder(Frozen):
    broker_order_id: str
    status: OrderStatus
    fills: tuple[Fill, ...] = ()
    stop_order_id: str | None = None
    # False when the stop the order carried is missing or already dead.
    stop_works: bool = True
    # Protective stops the broker had to cancel to send this order.
    stops_cancelled: tuple[str, ...] = ()
    # What else to tell the person, in our own words.
    note: str = ""


class Adjustment(Frozen):
    """A change to a position that no order made.

    A split or a name change, as the broker posted it and only once it added up. Or a
    review: the owner has looked at a position nobody could follow and accepted what
    the broker shows as the new starting point.
    """

    adjustment_id: str
    kind: Literal["split", "name_change", "review"]
    from_instrument: str
    to_instrument: str
    # Shares held before it and after it.
    removed: Decimal
    added: Decimal
    # It comes before every fill from this time on.
    at: AwareDatetime
    # What the broker says a reviewed position cost. None for the other kinds.
    cost_basis: Decimal | None = None


def timeline(fills: Iterable[Any], changes: Iterable[Any]) -> Iterator[Any]:
    """Fills in the order given, with each change before the first fill after it."""
    waiting = sorted(changes, key=lambda change: change.at)
    for fill in fills:
        while waiting and waiting[0].at <= fill.filled_at:
            yield waiting.pop(0)
        yield fill
    yield from waiting


class OrderRecord(Frozen):
    """One order as the broker remembers it, whoever placed it."""

    broker_order_id: str
    # The ID the sender gave it: our proposal ID on every order we send.
    client_order_id: str | None
    status: OrderStatus
    # Signed quantity ordered, by instrument key: positive buys, negative sells.
    quantities: dict[str, Decimal]
    limit_price: Decimal | None
    stop_price: Decimal | None
    submitted_at: AwareDatetime
    # The entry this order protects, for the stop an entry carried.
    attached_to: str | None = None
    # New shares for each share it was sent for, where a split changed a resting order
    # and the broker still shows the one we sent. Quantities and prices are as sent.
    split: Decimal = Decimal(1)


def filled_quantities(fills: Sequence[Fill], order_id: str) -> dict[str, Decimal]:
    """Signed quantity one order has filled, by instrument key."""
    total: dict[str, Decimal] = {}
    for fill in fills:
        if fill.broker_order_id == order_id:
            filled = total.get(fill.instrument, Decimal(0)) + fill.quantity
            total[fill.instrument] = filled
    return total


def open_orders(
    name: BrokerName, records: Iterable[OrderRecord], fills: Sequence[Fill]
) -> tuple[OpenOrder, ...]:
    """What rests at a broker, and how much of each order is left to fill."""
    resting = []
    for record in records:
        if record.status != "open":
            continue
        filled = filled_quantities(fills, record.broker_order_id)
        resting.append(
            OpenOrder(
                broker=name,
                broker_order_id=record.broker_order_id,
                remaining={
                    key: quantity * record.split - filled.get(key, Decimal(0))
                    for key, quantity in record.quantities.items()
                },
                attached=record.attached_to is not None,
            )
        )
    return tuple(resting)


class Book(Frozen):
    """One broker's account state, keyed by our alias and never its number."""

    equity: Decimal
    cash: Decimal
    day_start_equity: Decimal
    maintenance_requirement: Decimal
    positions: tuple[Position, ...]
    # Positions that do not follow from the account's fills, and what is not known of
    # each. Entries wait for the owner; a flatten may go on, and says so.
    unexplained: dict[str, str] = {}


class OrderHistory(Protocol):
    """The read-only part of a broker that reconciliation needs."""

    name: BrokerName

    def order_history(self) -> tuple[OrderRecord, ...]:
        """Every order the account has held, orders we never placed included."""
        ...

    def executions(self) -> tuple[Fill, ...]:
        """Every fill on the account, oldest first."""
        ...


class Broker(OrderHistory, Protocol):
    # Whether orders only exist in memory. Any other broker's orders need a person's
    # confirmation each time.
    simulated: bool
    # Whether the account is proven to hold no real money. Orders may go unasked only
    # where this is True, and a broker that does not say so is taken to be live.
    paper: bool
    # Whether the terms its prices come under let a model read them.
    prices_to_model: bool
    # What the person agrees to with an entry that carries a stop, when part of it may
    # fill with no stop at work: a fixed sentence, among its terms. None when a broker
    # guards each share as it fills.
    follow_up: str | None

    def adjustments(self) -> tuple[tuple[Adjustment, ...], frozenset[str]]:
        """Splits and name changes behind the positions, oldest first.

        With them the instruments whose position does not follow yet, of which nothing
        can be said either way.
        """
        ...

    def heed(self, kill_switch_on: Callable[[], bool]) -> None:
        """Take the kill switch to look at right before an entry is sent, and while
        one is waited for."""
        ...

    def closed_since(self) -> datetime | None:
        """When the market last closed, while an order sent now waits for the next open.

        None when this broker takes orders while the market trades. A price as of that
        close is then the newest there can be.
        """
        ...

    def refusal(self, order: Order) -> str | None:
        """Why this broker can never take such an order, or None. Reads nothing."""
        ...

    def terms(self, order: Order) -> tuple[str, ...]:
        """What the broker adds to an order, as lines the person must see."""
        ...

    def find(self, client_order_id: str) -> BrokerOrder | None:
        """The order sent with this ID, or None when the broker shows none."""
        ...

    def book(self, account_alias: str, today: date) -> Book: ...

    def quotes(self, keys: set[str]) -> dict[str, Quote]: ...

    def borrow(self, symbol: str) -> Borrow | None: ...

    def leverage(self, symbol: str) -> Decimal | None:
        """How many times a fund moves what it follows, 1 for any other stock. None
        when it is not known."""
        ...

    def day_trades_5d(self, today: date) -> int: ...

    def loss_sales(self, since: date) -> tuple[LossSale, ...]: ...

    def submit(self, order: Order, client_order_id: str, today: date) -> BrokerOrder:
        """Send an order.

        A closing order must never open a position: the broker cancels one whose
        position is gone, and keeps an entry's attached stop within what is held.

        Raises OrderRefused when the order does not exist. After any other error it
        may exist, and it must not be sent again.
        """
        ...

    def replace_stop(
        self, broker_order_id: str, order: Order, client_order_id: str, today: date
    ) -> BrokerOrder:
        """Put a stop in the place of one at rest, for the same shares.

        One of the two rests at every moment. Raises OrderRefused when the old one
        stays as it was, or says that it is gone. Any other error leaves it unknown
        which of the two rests.
        """
        ...

    def cancel(self, broker_order_id: str) -> bool:
        """Cancel an open order. True only once the broker confirms it."""
        ...

    def cancel_all(self) -> int: ...


class SimHistory(Frozen):
    """What one simulator run remembers, as its file holds it. It cannot trade."""

    name: BrokerName
    run_id: str
    started_at: AwareDatetime
    orders: tuple[OrderRecord, ...]
    fills: tuple[Fill, ...]

    @classmethod
    def read(cls, path: Path) -> "SimHistory":
        return cls.model_validate_json(path.read_bytes())

    def order_history(self) -> tuple[OrderRecord, ...]:
        return self.orders

    def executions(self) -> tuple[Fill, ...]:
        return self.fills


class _Holding:
    def __init__(
        self,
        underlying: str,
        asset_class: str,
        option: OptionContract | None,
        opened_on: date,
    ) -> None:
        self.underlying = underlying
        self.asset_class = asset_class
        self.option = option
        self.opened_on = opened_on
        self.quantity = Decimal(0)
        self.cost_basis = Decimal(0)


def _opens_a_call(leg: Leg) -> bool:
    return leg.option.right == "call" and leg.effect == "open"


def _end_of(day: date) -> datetime:
    return datetime.combine(day, options.LAST_TRADE, EXCHANGE_TIME)


def _entry_cash(order: Order) -> Decimal:
    """The cash an entry with a limit ties up."""
    if options.is_option(order):
        return options.cash_needed(order)
    return order.quantity * order.limit_price


class SimBroker:
    """An in-memory broker for tests and rehearsal.

    Positions, cash and open orders are lost on exit. With a history directory,
    the run's orders and fills stay in `sim-<run id>.json` there.
    """

    simulated = True
    paper = True
    prices_to_model = True
    follow_up = None

    def __init__(
        self,
        cash: Decimal,
        quotes: dict[str, Quote] | None = None,
        borrow: dict[str, Borrow] | None = None,
        leverage: dict[str, Decimal] | None = None,
        name: BrokerName = "alpaca",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        history_dir: Path | None = None,
    ) -> None:
        self.name: BrokerName = name
        self.clock = clock
        self.cash = cash
        self.day_start_equity = cash
        self.day = clock().astimezone(EXCHANGE_TIME).date()
        self.market = dict(quotes or {})
        self.borrowable = dict(borrow or {})
        self.multiples = dict(leverage or {})
        self.holdings: dict[str, _Holding] = {}
        self.open_orders: dict[str, Order] = {}
        self.protective: set[str] = set()
        self.stops_for: dict[str, str] = {}
        self.fills: list[Fill] = []
        self.records: dict[str, OrderRecord] = {}
        self.losses: list[LossSale] = []
        self.day_trades: list[date] = []
        # Order IDs are unique per simulator run, so a restart never reuses one.
        self.run_id = uuid4().hex[:12]
        self._next_id = 0
        self.started_at = clock()
        self._history_path: Path | None = None
        if history_dir is not None:
            history_dir.mkdir(parents=True, exist_ok=True)
            self._history_path = history_dir / f"sim-{self.run_id}.json"
        self._save()

    @classmethod
    def from_file(cls, path: Path, history_dir: Path | None = None) -> "SimBroker":
        state = json.loads(path.read_bytes(), parse_float=Decimal)
        return cls(
            Decimal(state["cash"]),
            {
                key: Quote.model_validate(q)
                for key, q in state.get("quotes", {}).items()
            },
            {
                key: Borrow.model_validate(b)
                for key, b in state.get("borrow", {}).items()
            },
            {key: Decimal(value) for key, value in state.get("leverage", {}).items()},
            history_dir=history_dir,
        )

    def _save(self) -> None:
        """Replace the history file, so a reader never meets a half-written one."""
        if self._history_path is None:
            return
        history = SimHistory(
            name=self.name,
            run_id=self.run_id,
            started_at=self.started_at,
            orders=self.order_history(),
            fills=self.executions(),
        )
        partial = self._history_path.with_suffix(".tmp")
        partial.write_text(history.model_dump_json())
        os.replace(partial, self._history_path)

    def _remember(
        self,
        order_id: str,
        order: Order,
        status: OrderStatus,
        client_order_id: str | None = None,
        attached_to: str | None = None,
    ) -> None:
        self.records[order_id] = OrderRecord(
            broker_order_id=order_id,
            client_order_id=client_order_id,
            status=status,
            quantities=order_quantities(order),
            limit_price=order.limit_price,
            stop_price=order.stop_price,
            submitted_at=self.clock(),
            attached_to=attached_to,
        )

    def _mark(self, order_id: str, status: OrderStatus) -> None:
        record = self.records[order_id]
        self.records[order_id] = record.model_copy(update={"status": status})

    def _start_day(self) -> None:
        """At the first call of a New York day, start it from the last prices known.

        Every call that moves money or a price comes here first, so the day's loss
        is measured from where the day before ended.
        """
        day = self.clock().astimezone(EXCHANGE_TIME).date()
        if day > self.day:
            # As the day before ended, with its options still marked.
            self.day_start_equity = self._equity()
            self.day = day
            self._end_option_orders()
            self._expire(day)
            self._save()

    def _end_option_orders(self) -> None:
        """Orders for options last for the day, as at Alpaca."""
        for order_id, order in list(self.open_orders.items()):
            if options.is_option(order):
                self._retire(order_id)

    def _expire(self, today: date) -> None:
        """Settle options whose last day has passed, at the last price of their stock.

        As Alpaca (docs/options-expiration-0-dte-faq-1): a cent or more in the money is
        exercised, or assigned when it was sold, if the account can carry the shares.
        If not, the options are closed for what they are worth.
        """
        over: dict[tuple[date, str], list[str]] = {}
        for key, item in self.holdings.items():
            if item.option is not None and item.option.expiry < today:
                over.setdefault((item.option.expiry, item.underlying), []).append(key)
        for (day, name), keys in sorted(over.items()):
            self._settle(name, day, keys)
        self._fit_closing_orders()

    def _settle(self, name: str, day: date, keys: list[str]) -> None:
        """What becomes of the options on one stock that ended on one day."""
        spot = self.market[name].price
        worth = {
            key: options.intrinsic(self.holdings[key].option, spot) for key in keys
        }
        into = {key: self._shares_into(key) for key in keys if worth[key] > 0}
        stock = self.holdings.get(name)
        shares = sum(into.values()) + (stock.quantity if stock else 0)
        pays = sum(
            size * self.holdings[key].option.strike for key, size in into.items()
        )
        carried = shares >= 0 and self.cash >= pays
        # Shares come in before they go out, so that a pair never sells short.
        for key in sorted(keys, key=lambda key: -into.get(key, Decimal(0))):
            size = self.holdings[key].quantity
            if key in into and carried:
                kind = "assignment" if size < 0 else "exercise"
                self._deliver(kind, key, abs(size), _end_of(day))
            else:
                self._happen("expiry", key, -size, worth[key], _end_of(day))

    def _shares_into(self, key: str) -> Decimal:
        """Shares that come in when a held option is exercised. Below zero they go."""
        item = self.holdings[key]
        sign = 1 if item.option.right == "call" else -1
        return sign * item.quantity * options.OPTION_MULTIPLIER

    def _deliver(
        self, kind: OptionEvent, key: str, contracts: Decimal, at: datetime
    ) -> None:
        """Contracts are gone, and the shares change hands at the strike.

        What the option cost or brought in goes into the shares: a loss on it alone
        would be none.
        """
        item = self.holdings[key]
        part, option = contracts / abs(item.quantity), item.option
        moved = self._shares_into(key) * part
        premium = item.cost_basis / item.quantity / options.OPTION_MULTIPLIER
        basis = options.share_basis(option, premium)
        self._happen(kind, key, -item.quantity * part, Decimal(0), at, premium)
        self._happen(kind, item.underlying, moved, option.strike, at, basis)

    def _happen(
        self,
        kind: OptionEvent,
        key: str,
        quantity: Decimal,
        price: Decimal,
        at: datetime,
        basis: Decimal | None = None,
    ) -> None:
        """A fill that no order made."""
        name, option = options.read_key(key)
        leg = Leg(
            asset_class="stock" if option is None else "option",
            side="buy" if quantity > 0 else "sell",
            effect="close",
            option=option,
        )
        trades = len(self.day_trades)
        day = at.astimezone(EXCHANGE_TIME).date()
        self._apply(name, leg, key, quantity, price, day, basis)
        del self.day_trades[trades:]  # nobody traded
        number = len(self.fills) + 1
        self.fills.append(
            Fill(
                fill_id=f"sim-{self.run_id}-event-{number}",
                broker_order_id=f"{kind}-{self.run_id}-{number}",
                instrument=key,
                quantity=quantity,
                price=price,
                filled_at=at,
                event=kind,
            )
        )

    def assign(self, key: str, contracts: Decimal) -> None:
        """Whoever bought an option we sold exercises it early, as anybody can."""
        self._start_day()
        held = self.holdings.get(key)
        if held is None or held.quantity > -contracts:
            raise ValueError("That many of this option were not sold")
        self._deliver("assignment", key, contracts, self.clock())
        self._fit_closing_orders()
        self._save()

    def _equity(self) -> Decimal:
        return self.cash + sum(
            holding.quantity * key_multiplier(key) * self.market[key].price
            for key, holding in self.holdings.items()
        )

    def book(self, account_alias: str, today: date) -> Book:
        self._start_day()
        positions = tuple(
            Position(
                account_alias=account_alias,
                broker=self.name,
                underlying=holding.underlying,
                asset_class=holding.asset_class,
                option=holding.option,
                quantity=holding.quantity,
                cost_basis=holding.cost_basis,
                price=self.market[key].price,
                delta=self.market[key].delta,
                opened_on=holding.opened_on,
            )
            for key, holding in sorted(self.holdings.items())
        )
        short = sum(
            -position.value
            for position in positions
            if position.asset_class == "stock" and position.quantity < 0
        )
        return Book(
            equity=self._equity(),
            cash=self.cash,
            day_start_equity=self.day_start_equity,
            maintenance_requirement=short * SIM_SHORT_MAINTENANCE,
            positions=positions,
        )

    def adjustments(self) -> tuple[tuple[Adjustment, ...], frozenset[str]]:
        return (), frozenset()

    def heed(self, kill_switch_on: Callable[[], bool]) -> None:
        return None  # an order fills or rests at once, so there is no wait to end

    def closed_since(self) -> datetime | None:
        return None

    def refusal(self, order: Order) -> str | None:
        if any(leg.option is None for leg in order.legs):
            return None
        why = options.refusal(order)
        return why and f"Not supported, as at Alpaca: {why}."

    def terms(self, order: Order) -> tuple[str, ...]:
        return options.terms(order) if options.is_option(order) else ()

    def find(self, client_order_id: str) -> BrokerOrder | None:
        for order_id, record in self.records.items():
            if record.client_order_id == client_order_id:
                stop_id = f"{order_id}-stop"
                return BrokerOrder(
                    broker_order_id=order_id,
                    status=record.status,
                    stop_order_id=stop_id if stop_id in self.records else None,
                )
        return None

    def quotes(self, keys: set[str]) -> dict[str, Quote]:
        return {key: self.market[key] for key in keys if key in self.market}

    def borrow(self, symbol: str) -> Borrow | None:
        return self.borrowable.get(symbol)

    def leverage(self, symbol: str) -> Decimal | None:
        return self.multiples.get(symbol, Decimal(1))

    def day_trades_5d(self, today: date) -> int:
        return sum(0 <= (today - day).days <= 6 for day in self.day_trades)

    def loss_sales(self, since: date) -> tuple[LossSale, ...]:
        return tuple(sale for sale in self.losses if sale.sold_on >= since)

    def submit(self, order: Order, client_order_id: str, today: date) -> BrokerOrder:
        self._start_day()
        self._refuse_second_stop(order)
        self._refuse_uncovered_call(order)
        self._refuse_promised_cash(order)
        self._next_id += 1
        order_id = f"sim-{self.run_id}-{self._next_id}"
        keys = {instrument_key(order.underlying, leg.option) for leg in order.legs}
        if not keys <= set(self.market):
            self._remember(order_id, order, "rejected", client_order_id)
            self._save()
            return BrokerOrder(broker_order_id=order_id, status="rejected")
        stop_id = None
        if order.attached_stop is not None:
            stop_id = f"{order_id}-stop"
            self.stops_for[order_id] = stop_id
        self.open_orders[order_id] = order
        self._remember(order_id, order, "open", client_order_id)
        self._fit_closing_orders()
        before = len(self.fills)
        self._work(today)
        self._save()
        fills = tuple(f for f in self.fills[before:] if f.broker_order_id == order_id)
        return BrokerOrder(
            broker_order_id=order_id,
            status=self.records[order_id].status,
            fills=fills,
            stop_order_id=stop_id,
        )

    def _free_shares(self, name: str) -> Decimal:
        """Shares of a stock that no sold call and no resting order has a claim on."""
        stock = self.holdings.get(name)
        free = stock.quantity if stock else Decimal(0)
        for item in self.holdings.values():
            call = item.option is not None and item.option.right == "call"
            if call and item.underlying == name and item.quantity < 0:
                free += item.quantity * options.OPTION_MULTIPLIER
        return free - sum(
            leg.ratio * resting.quantity * leg.multiplier
            for resting in self.open_orders.values()
            for leg in resting.legs
            if resting.underlying == name
            and leg.side == "sell"
            and (leg.option is None or _opens_a_call(leg))
        )

    def _refuse_uncovered_call(self, order: Order) -> None:
        """As Alpaca: a single call is sold on shares that nothing else has a claim on.

        A call bought before does not cover it. The two are sold as one spread.
        """
        leg = order.legs[0]
        sold = order.purpose == "entry" and leg.side == "sell" and len(order.legs) == 1
        if not sold or leg.option is None or leg.option.right != "call":
            return
        free = self._free_shares(order.underlying)
        if free < order.quantity * leg.multiplier:
            raise OrderRefused(
                "Refused: the shares that would cover this call are not free"
            )

    def _refuse_promised_cash(self, order: Order) -> None:
        """As the adapter: what options can come to owe is not there for an entry."""
        if order.purpose != "entry" or order.limit_price is None:
            return
        sizes = {key: item.quantity for key, item in self.holdings.items()}
        waiting = [
            item
            for item in self.open_orders.values()
            if item.purpose == "entry" and item.limit_price is not None
        ]
        kept = options.cash_kept(sizes)
        kept += sum(_entry_cash(item) for item in waiting if options.is_option(item))
        if not options.is_option(order) and not kept:
            return
        # Alpaca opens no option at all while a stock entry waits.
        kept += sum(
            _entry_cash(item) for item in waiting if not options.is_option(item)
        )
        short = sum(
            abs(item.quantity) * self.market[key].price
            for key, item in self.holdings.items()
            if item.option is None and item.quantity < 0
        )
        # What a short was sold for is in the cash, and as much again is kept for it.
        if _entry_cash(order) > self.cash - 2 * short - kept:
            raise OrderRefused(
                "Refused: the account's own cash does not cover the most this can come "
                "to owe, beside what is promised already."
            )

    def _refuse_second_stop(self, order: Order) -> None:
        """As Alpaca: shares that have a stop take no other. Move the one there is."""
        if order.purpose == "entry" or order.stop_price is None:
            return
        for key, quantity in order_quantities(order).items():
            guarded = sum(
                abs(order_quantities(resting).get(key, Decimal(0)))
                for resting in self.open_orders.values()
                if resting.purpose != "entry" and resting.stop_price is not None
            )
            holding = self.holdings.get(key)
            held = abs(holding.quantity) if holding is not None else Decimal(0)
            if guarded and abs(quantity) > held - guarded:
                raise OrderRefused(
                    "Refused: a stop already rests for these shares. Move that one."
                )

    def replace_stop(
        self, broker_order_id: str, order: Order, client_order_id: str, today: date
    ) -> BrokerOrder:
        self._start_day()
        old = self.open_orders.get(broker_order_id)
        if old is None or old.stop_price is None:
            raise OrderRefused("Refused: that stop no longer rests")
        if order_quantities(old) != order_quantities(order):
            raise OrderRefused("Refused: that stop is for other shares. It stays.")
        self._next_id += 1
        order_id = f"sim-{self.run_id}-{self._next_id}"
        guards = self.records[broker_order_id].attached_to
        # In one step, so that one of the two rests at every moment.
        self.open_orders = {
            (order_id if key == broker_order_id else key): (
                order if key == broker_order_id else resting
            )
            for key, resting in self.open_orders.items()
        }
        if broker_order_id in self.protective:
            self.protective.discard(broker_order_id)
            self.protective.add(order_id)
        self._mark(broker_order_id, "cancelled")
        self._remember(order_id, order, "open", client_order_id, guards)
        self._work(today)
        self._save()
        return BrokerOrder(
            broker_order_id=order_id, status=self.records[order_id].status
        )

    def set_quote(self, key: str, quote: Quote, today: date) -> None:
        """Move a price and fill every resting order it reaches."""
        self._start_day()
        self.market[key] = quote
        self._work(today)
        self._save()

    def executions(self) -> tuple[Fill, ...]:
        return tuple(self.fills)

    def order_history(self) -> tuple[OrderRecord, ...]:
        return tuple(self.records.values())

    def _work(self, today: date) -> None:
        """Fill resting orders until none can fill at the current quotes."""
        progress = True
        while progress:
            progress = False
            for order_id in list(self.open_orders):
                # An earlier fill can have cancelled this order, or shrunk it.
                order = self.open_orders.get(order_id)
                if order is not None and self._fill(order_id, order, today):
                    progress = True

    def _fill(self, order_id: str, order: Order, today: date) -> bool:
        legs = []
        for leg in order.legs:
            quote = self.market.get(instrument_key(order.underlying, leg.option))
            if quote is None:
                return False
            legs.append((leg, quote.price))
        multi = len(order.legs) > 1
        net = sum((leg.sign if multi else 1) * leg.ratio * price for leg, price in legs)
        buying = multi or order.legs[0].side == "buy"
        if order.stop_price is not None:
            triggered = net >= order.stop_price if buying else net <= order.stop_price
            if not triggered:
                return False
        if order.limit_price is not None and not (
            order.limit_price >= net if buying else order.limit_price <= net
        ):
            return False
        del self.open_orders[order_id]
        self.protective.discard(order_id)
        self._mark(order_id, "filled")
        filled_at = self.clock()
        for leg, price in legs:
            key = instrument_key(order.underlying, leg.option)
            quantity = leg.sign * leg.ratio * order.quantity
            self._apply(order.underlying, leg, key, quantity, price, today)
            self.fills.append(
                Fill(
                    fill_id=f"{order_id}-{len(self.fills) + 1}",
                    broker_order_id=order_id,
                    instrument=key,
                    quantity=quantity,
                    price=price,
                    filled_at=filled_at,
                )
            )
        self._rest_stop(order_id, order)
        self._fit_closing_orders()
        return True

    def _rest_stop(self, order_id: str, order: Order) -> None:
        """Rest the stop a filled entry carried, for all the entry bought or sold."""
        stop_id = self.stops_for.pop(order_id, None)
        if stop_id is None:
            return
        leg = order.legs[0]
        side = "sell" if leg.side == "buy" else "buy"
        self.open_orders[stop_id] = Order(
            strategy_id=order.strategy_id,
            account_alias=order.account_alias,
            underlying=order.underlying,
            legs=(leg.model_copy(update={"side": side, "effect": "close"}),),
            quantity=order.quantity,
            order_type="stop",
            stop_price=order.attached_stop,
            purpose="exit",
            source=order.source,
        )
        self.protective.add(stop_id)
        self._remember(stop_id, self.open_orders[stop_id], "open", attached_to=order_id)

    def _fit_closing_orders(self) -> None:
        """Keep every resting closing order within the position it closes.

        A protective stop shrinks to what is held. Any other closing order, larger
        than what the ones before it leave, is cancelled. Both are cancelled when
        nothing is left to close, so no closing order opens a position.
        """
        claimed: dict[str, Decimal] = {}
        for order_id, order in list(self.open_orders.items()):
            if order_id in self.protective:
                self._fit_stop(order_id, order)
            elif order.purpose != "entry":
                self._fit_exit(order_id, order, claimed)

    def _closable(self, key: str, quantity: Decimal) -> Decimal:
        """How much of a signed closing quantity the held position covers."""
        holding = self.holdings.get(key)
        if holding is None or holding.quantity * quantity >= 0:
            return Decimal(0)
        return min(abs(holding.quantity), abs(quantity))

    def _fit_stop(self, stop_id: str, stop: Order) -> None:
        ((key, quantity),) = order_quantities(stop).items()
        size = self._closable(key, quantity)
        if size == 0:
            self._retire(stop_id)
        elif size < stop.quantity:
            shrunk = stop.model_copy(update={"quantity": size})
            self.open_orders[stop_id] = shrunk
            record = self.records[stop_id]
            self.records[stop_id] = record.model_copy(
                update={"quantities": order_quantities(shrunk)}
            )

    def _fit_exit(
        self, order_id: str, order: Order, claimed: dict[str, Decimal]
    ) -> None:
        """Cancel an exit that does not fit, else add it to what is claimed."""
        wanted = {
            key: claimed.get(key, Decimal(0)) + quantity
            for key, quantity in order_quantities(order).items()
        }
        fits = all(
            self._closable(key, wanted[key]) == abs(wanted[key]) for key in wanted
        )
        if fits:
            claimed |= wanted
        else:
            self._retire(order_id)

    def _retire(self, order_id: str) -> None:
        del self.open_orders[order_id]
        self.stops_for.pop(order_id, None)
        self.protective.discard(order_id)
        self._mark(order_id, "cancelled")

    def _apply(self, underlying, leg, key, quantity, price, today, basis=None) -> None:
        """Add a fill to the book. Past flat, the rest opens at the fill price.

        `basis` is the price it counts at for gain and loss, where that is another.
        """
        self.cash -= quantity * leg.multiplier * price
        value = leg.multiplier * (price if basis is None else basis)
        holding = self.holdings.get(key)
        if holding is None:
            holding = _Holding(underlying, leg.asset_class, leg.option, today)
            self.holdings[key] = holding
        sign = 1 if quantity > 0 else -1
        closed = self._closable(key, quantity)
        opened = abs(quantity) - closed
        if closed:
            released = holding.cost_basis * closed / abs(holding.quantity)
            if -sign * closed * value < released:
                self.losses.append(LossSale(underlying=underlying, sold_on=today))
            if holding.opened_on == today:
                self.day_trades.append(today)
            holding.cost_basis -= released
            holding.opened_on = today if opened else holding.opened_on
        holding.cost_basis += sign * opened * value
        holding.quantity += quantity
        if holding.quantity == 0:
            del self.holdings[key]

    def cancel(self, broker_order_id: str) -> bool:
        if broker_order_id in self.protective:
            raise ValueError("A protective stop is cancelled by closing its position")
        if broker_order_id not in self.open_orders:
            return False
        self._retire(broker_order_id)
        self._save()
        return True

    def cancel_all(self) -> int:
        """Cancel every open order except protective stops, which guard positions."""
        cancelled = [key for key in self.open_orders if key not in self.protective]
        for key in cancelled:
            self._retire(key)
        self._save()
        return len(cancelled)
