"""The broker interface the gateway routes to, and a simulated broker.

No live adapter exists yet. The simulator fills marketable orders at the quote
so the gate, ledger and confirmation flow can be exercised without a broker.
Resting limit and stop orders fill when `set_quote` moves the price through
them. An entry's attached stop rests at the simulator as a protective order
once the entry fills, and is cancelled when its position is closed.
"""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal, Protocol
from uuid import uuid4

from quantflux_exec.models import (
    Borrow,
    BrokerName,
    Frozen,
    LossSale,
    OptionContract,
    Order,
    Position,
    Quote,
    instrument_key,
)

SIM_SHORT_MAINTENANCE = Decimal("0.30")


class Fill(Frozen):
    fill_id: str
    broker_order_id: str
    instrument: str
    quantity: Decimal
    price: Decimal


class BrokerOrder(Frozen):
    broker_order_id: str
    status: Literal["open", "filled", "rejected", "cancelled"]
    fills: tuple[Fill, ...] = ()
    stop_order_id: str | None = None


class Book(Frozen):
    """One broker's account state, keyed by our alias and never its number."""

    equity: Decimal
    cash: Decimal
    day_start_equity: Decimal
    maintenance_requirement: Decimal
    positions: tuple[Position, ...]


class Broker(Protocol):
    name: BrokerName

    def book(self, account_alias: str, today: date) -> Book: ...

    def quotes(self, keys: set[str]) -> dict[str, Quote]: ...

    def borrow(self, symbol: str) -> Borrow | None: ...

    def day_trades_5d(self, today: date) -> int: ...

    def loss_sales(self, since: date) -> tuple[LossSale, ...]: ...

    def submit(
        self, order: Order, client_order_id: str, today: date
    ) -> BrokerOrder: ...

    def executions(self) -> tuple[Fill, ...]: ...

    def cancel(self, broker_order_id: str) -> bool: ...

    def cancel_all(self) -> int: ...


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


class SimBroker:
    """An in-memory broker for tests and rehearsal. State is lost on exit."""

    def __init__(
        self,
        cash: Decimal,
        quotes: dict[str, Quote] | None = None,
        borrow: dict[str, Borrow] | None = None,
        name: BrokerName = "alpaca",
    ) -> None:
        self.name: BrokerName = name
        self.cash = cash
        self.day_start_equity = cash
        self.market = dict(quotes or {})
        self.borrowable = dict(borrow or {})
        self.holdings: dict[str, _Holding] = {}
        self.open_orders: dict[str, Order] = {}
        self.protective: set[str] = set()
        self.stops_for: dict[str, str] = {}
        self.fills: list[Fill] = []
        self.losses: list[LossSale] = []
        self.day_trades: list[date] = []
        # Order IDs are unique per simulator run, so a restart never reuses one.
        self.run_id = uuid4().hex[:12]
        self._next_id = 0

    @classmethod
    def from_file(cls, path: Path) -> "SimBroker":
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
        )

    def book(self, account_alias: str, today: date) -> Book:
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
            equity=self.cash + sum(position.value for position in positions),
            cash=self.cash,
            day_start_equity=self.day_start_equity,
            maintenance_requirement=short * SIM_SHORT_MAINTENANCE,
            positions=positions,
        )

    def quotes(self, keys: set[str]) -> dict[str, Quote]:
        return {key: self.market[key] for key in keys if key in self.market}

    def borrow(self, symbol: str) -> Borrow | None:
        return self.borrowable.get(symbol)

    def day_trades_5d(self, today: date) -> int:
        return sum(0 <= (today - day).days <= 6 for day in self.day_trades)

    def loss_sales(self, since: date) -> tuple[LossSale, ...]:
        return tuple(sale for sale in self.losses if sale.sold_on >= since)

    def submit(self, order: Order, client_order_id: str, today: date) -> BrokerOrder:
        self._next_id += 1
        order_id = f"sim-{self.run_id}-{self._next_id}"
        keys = {instrument_key(order.underlying, leg.option) for leg in order.legs}
        if not keys <= set(self.market):
            return BrokerOrder(broker_order_id=order_id, status="rejected")
        stop_id = None
        if order.attached_stop is not None:
            stop_id = f"{order_id}-stop"
            self.stops_for[order_id] = stop_id
        self.open_orders[order_id] = order
        before = len(self.fills)
        self._work(today)
        fills = tuple(f for f in self.fills[before:] if f.broker_order_id == order_id)
        return BrokerOrder(
            broker_order_id=order_id,
            status="open" if order_id in self.open_orders else "filled",
            fills=fills,
            stop_order_id=stop_id,
        )

    def set_quote(self, key: str, quote: Quote, today: date) -> None:
        """Move a price and fill every resting order it reaches."""
        self.market[key] = quote
        self._work(today)

    def executions(self) -> tuple[Fill, ...]:
        return tuple(self.fills)

    def _work(self, today: date) -> None:
        """Fill resting orders until none can fill at the current quotes."""
        progress = True
        while progress:
            progress = False
            for order_id, order in list(self.open_orders.items()):
                if order_id in self.open_orders and self._fill(order_id, order, today):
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
        if order.limit_price is not None:
            if not (order.limit_price >= net if buying else order.limit_price <= net):
                return False
        del self.open_orders[order_id]
        self.protective.discard(order_id)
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
                )
            )
        stop_id = self.stops_for.pop(order_id, None)
        if stop_id is not None:
            leg = order.legs[0]
            closing = leg.model_copy(
                update={
                    "side": "sell" if leg.side == "buy" else "buy",
                    "effect": "close",
                }
            )
            self.open_orders[stop_id] = Order(
                strategy_id=order.strategy_id,
                account_alias=order.account_alias,
                underlying=order.underlying,
                legs=(closing,),
                quantity=order.quantity * leg.ratio,
                order_type="stop",
                stop_price=order.attached_stop,
                purpose="exit",
                source=order.source,
            )
            self.protective.add(stop_id)
        self._retire_stops()
        return True

    def _retire_stops(self) -> None:
        """Cancel protective stops whose position is gone or too small to close."""
        for stop_id in sorted(self.protective):
            stop = self.open_orders[stop_id]
            leg = stop.legs[0]
            holding = self.holdings.get(instrument_key(stop.underlying, leg.option))
            held = Decimal(0) if holding is None else holding.quantity
            if held * leg.sign >= 0 or abs(held) < stop.quantity:
                del self.open_orders[stop_id]
                self.protective.discard(stop_id)

    def _apply(self, underlying, leg, key, quantity, price, today) -> None:
        amount = quantity * leg.multiplier * price
        self.cash -= amount
        holding = self.holdings.get(key)
        if holding is None:
            holding = _Holding(underlying, leg.asset_class, leg.option, today)
            self.holdings[key] = holding
        if holding.quantity * quantity < 0:
            released = holding.cost_basis * abs(quantity) / abs(holding.quantity)
            if -amount < released:
                self.losses.append(LossSale(underlying=underlying, sold_on=today))
            if holding.opened_on == today:
                self.day_trades.append(today)
            holding.cost_basis -= released
        else:
            holding.cost_basis += amount
        holding.quantity += quantity
        if holding.quantity == 0:
            del self.holdings[key]

    def cancel(self, broker_order_id: str) -> bool:
        if broker_order_id in self.protective:
            raise ValueError("A protective stop is cancelled by closing its position")
        self.stops_for.pop(broker_order_id, None)
        return self.open_orders.pop(broker_order_id, None) is not None

    def cancel_all(self) -> int:
        """Cancel every open order except protective stops, which guard positions."""
        cancelled = [key for key in self.open_orders if key not in self.protective]
        for key in cancelled:
            del self.open_orders[key]
            self.stops_for.pop(key, None)
        return len(cancelled)
