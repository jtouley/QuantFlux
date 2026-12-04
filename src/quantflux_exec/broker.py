"""The broker interface the gateway routes to, and a simulated broker.

No live adapter exists yet. The simulator fills marketable orders at the quote
so the gate, ledger and confirmation flow can be exercised without a broker.
"""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal, Protocol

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
    instrument: str
    quantity: Decimal
    price: Decimal


class BrokerOrder(Frozen):
    broker_order_id: str
    status: Literal["open", "filled", "rejected", "cancelled"]
    fills: tuple[Fill, ...] = ()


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
        self.losses: list[LossSale] = []
        self.day_trades: list[date] = []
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
        order_id = f"sim-{self._next_id}"
        prices = {}
        for leg in order.legs:
            quote = self.market.get(instrument_key(order.underlying, leg.option))
            if quote is None:
                return BrokerOrder(broker_order_id=order_id, status="rejected")
            prices[leg] = quote.price
        multi = len(order.legs) > 1
        net = sum(
            (leg.sign if multi else 1) * leg.ratio * prices[leg] for leg in prices
        )
        buying = multi or order.legs[0].side == "buy"
        marketable = order.order_type == "market" or (
            order.order_type == "limit"
            and (order.limit_price >= net if buying else order.limit_price <= net)
        )
        if not marketable:
            self.open_orders[order_id] = order
            return BrokerOrder(broker_order_id=order_id, status="open")
        fills = []
        for leg, price in prices.items():
            key = instrument_key(order.underlying, leg.option)
            quantity = leg.sign * leg.ratio * order.quantity
            self._apply(order.underlying, leg, key, quantity, price, today)
            fills.append(Fill(instrument=key, quantity=quantity, price=price))
        return BrokerOrder(
            broker_order_id=order_id, status="filled", fills=tuple(fills)
        )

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
        return self.open_orders.pop(broker_order_id, None) is not None

    def cancel_all(self) -> int:
        count = len(self.open_orders)
        self.open_orders.clear()
        return count
