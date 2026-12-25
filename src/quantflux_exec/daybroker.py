"""The gateway's broker for an account that trades once a day, without any broker.

The account is not kept anywhere. It is worked out from the ledger each time: the cash
it opened with, every order the gateway recorded, every cancel, and every session as it
was settled, prices included (`daybook`). The same ledger gives the same account on any
machine, and a price the vendor corrects later changes nothing that has happened.

Orders are taken between a close and the next open and at no other time. The ledger's
own time of an order decides whether it was in time, so an order recorded late is missed
even if this broker took it.
"""

import json
from collections.abc import Callable, Iterable
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from quantflux_exec.broker import (
    Adjustment,
    Book,
    BrokerError,
    BrokerOrder,
    Fill,
    OrderRecord,
    OrderRefused,
)
from quantflux_exec.daybook import (
    DayBar,
    DayBook,
    Margin,
    Sent,
    Session,
    rebuild,
    stop_id,
)
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import (
    Borrow,
    BrokerName,
    LossSale,
    Order,
    Position,
    Quote,
)


class Opening:
    """What an account started with, from its ledger. Written once."""

    def __init__(self, ledger: Ledger) -> None:
        events = list(ledger.events("opening"))
        if len(events) != 1:
            raise BrokerError(f"The ledger holds {len(events)} openings, and needs one")
        self.payload: dict[str, Any] = events[0]["payload"]
        self.cash = Decimal(self.payload["cash"])
        self.margin = Margin.model_validate(self.payload["margin"])


def recorded_sessions(ledger: Ledger) -> list[Session]:
    """Every session the account went through, in order. Never one twice."""
    found = [Session.model_validate(e["payload"]) for e in ledger.events("session")]
    if len({item.session for item in found}) != len(found):
        raise BrokerError("The ledger settles one session twice")
    return sorted(found, key=lambda item: item.session)


def order_id_of(proposal_id: str) -> str:
    return f"day-{proposal_id}"


def recorded_orders(ledger: Ledger) -> list[Sent]:
    """Every order the gateway recorded as taken, at the time it recorded it."""
    found: dict[str, Sent] = {}
    for event in ledger.events("order"):
        payload = event["payload"]
        if payload["status"] != "open":
            continue
        proposal = ledger.read("proposal", payload["proposal_id"])
        if proposal is None:
            raise BrokerError("An order has no proposal in the ledger")
        sent = Sent(
            order_id=payload["broker_order_id"],
            proposal_id=payload["proposal_id"],
            order=Order.model_validate(proposal["payload"]["order"]),
            at=event["at"],
            for_session=proposal["payload"].get("for_session"),
        )
        found.setdefault(sent.order_id, sent)
    return list(found.values())


def recorded_cancels(ledger: Ledger) -> list[tuple[datetime, str]]:
    return [
        (datetime.fromisoformat(event["at"]), event["payload"]["broker_order_id"])
        for event in ledger.events("cancel")
        if event["payload"].get("cancelled") is True
    ]


def book_of(ledger: Ledger) -> DayBook:
    """The account as its ledger makes it."""
    opening = Opening(ledger)
    return rebuild(
        opening.cash,
        recorded_orders(ledger),
        recorded_cancels(ledger),
        recorded_sessions(ledger),
        opening.margin,
    )


def _requirement(book: DayBook, positions: Iterable[Position]) -> Decimal:
    """Equity the positions need: none where all are stocks bought with cash."""
    positions = tuple(positions)
    if all(item.quantity >= 0 for item in positions):
        return Decimal(0)
    needs = (book.margin.keeps(item.quantity, item.price) for item in positions)
    return sum(needs, Decimal(0))


class DayBroker:
    """An evening's view of the account. `next_open` is when its orders are due."""

    name: BrokerName = "alpaca"
    simulated = True
    paper = True
    prices_to_model = True
    follow_up = None

    def __init__(
        self,
        ledger: Ledger,
        next_open: datetime,
        for_session: date,
        clock: Callable[[], datetime],
    ) -> None:
        self.book_now = book_of(ledger)
        self.next_open = next_open
        self.for_session = for_session
        self.clock = clock
        # While orders are being sent, what is already committed counts as bought.
        self.committed_counts = False

    # Reading ------------------------------------------------------------------

    def _committed(self) -> dict[str, tuple[Decimal, Decimal]]:
        """Shares and money of entries that wait for the open, by stock. Below zero for
        a short."""
        found: dict[str, tuple[Decimal, Decimal]] = {}
        if not self.committed_counts:
            return found
        for item in self.book_now.open("entry"):
            shares, money = found.get(item.symbol, (Decimal(0), Decimal(0)))
            cost = self.book_now.costs[item.symbol]
            size = item.side * item.quantity
            pays = size * item.price * (1 + item.side * cost / 10_000)
            found[item.symbol] = (shares + size, money + pays)
        return found

    def book(self, account_alias: str, today: date) -> Book:
        now = self.book_now
        waiting = self._committed()
        positions = []
        for symbol in sorted(now.held.keys() | waiting.keys()):
            holding = now.held.get(symbol)
            shares, money = waiting.get(symbol, (Decimal(0), Decimal(0)))
            positions.append(
                Position(
                    account_alias=account_alias,
                    broker=self.name,
                    underlying=symbol,
                    asset_class="stock",
                    quantity=shares + (holding.quantity if holding else 0),
                    cost_basis=money + (holding.cost if holding else 0),
                    price=now.closes[symbol],
                    opened_on=holding.opened_on if holding else today,
                )
            )
        earlier = [day for day in now.marks if day < now.last.session]
        start = now.marks[max(earlier)] if earlier else now.equity
        return Book(
            equity=now.equity,
            # What a short is sold for is owed, and buys nothing.
            cash=now.free_cash - sum(max(0, money) for _, money in waiting.values()),
            day_start_equity=start,
            maintenance_requirement=_requirement(now, positions),
            positions=tuple(positions),
        )

    def price(self, symbol: str, bar: DayBar) -> None:
        """The last close and cost of a stock that is not held."""
        if symbol in self.book_now.held:
            return
        self.book_now.closes[symbol] = bar.close
        self.book_now.closed_at[symbol] = self.book_now.last.closes_at
        self.book_now.costs.pop(symbol, None)
        if bar.next_cost_bps is not None:
            self.book_now.costs[symbol] = bar.next_cost_bps

    def quotes(self, keys: set[str]) -> dict[str, Quote]:
        closes, at = self.book_now.closes, self.book_now.closed_at
        return {
            key: Quote(price=closes[key], as_of=at[key]) for key in keys if key in at
        }

    def closed_since(self) -> datetime | None:
        last = self.book_now.last
        open_again = self.clock() >= self.next_open
        return None if last is None or open_again else last.closes_at

    def order_history(self) -> tuple[OrderRecord, ...]:
        return self.book_now.records()

    def executions(self) -> tuple[Fill, ...]:
        return tuple(self.book_now.fills)

    def adjustments(self) -> tuple[tuple[Adjustment, ...], frozenset[str]]:
        return tuple(self.book_now.changes), frozenset()

    def heed(self, kill_switch_on: Callable[[], bool]) -> None:
        return None  # nothing is waited for: an order rests until the open

    def terms(self, order: Order) -> tuple[str, ...]:
        if order.purpose == "exit":
            return ("simulated: rests until it fills or is cancelled",)
        found = (f"simulated: for the session of {self.for_session} only",)
        if order.legs[0].side == "sell" and order.purpose == "entry":
            found += (
                "simulated: assumes the shares can be borrowed, at the declared fee",
            )
        return found

    def find(self, client_order_id: str) -> BrokerOrder | None:
        for item in self.book_now.orders.values():
            if item.proposal_id == client_order_id:
                return BrokerOrder(broker_order_id=item.order_id, status=item.status)
        return None

    def borrow(self, symbol: str) -> Borrow | None:
        """An assumption and no fact: every stock can be borrowed, at the declared fee.

        The backtester makes the same one. Nobody here knows what could be borrowed.
        """
        return Borrow(shortable=True, easy_to_borrow=True)

    def leverage(self, symbol: str) -> Decimal | None:
        """Not known here: the owner's limits say it for each stock a strategy names."""
        return None

    def day_trades_5d(self, today: date) -> int:
        return sum(0 <= (today - day).days <= 6 for day in self.book_now.day_trades)

    def loss_sales(self, since: date) -> tuple[LossSale, ...]:
        return tuple(sale for sale in self.book_now.losses if sale.sold_on >= since)

    # Trading ------------------------------------------------------------------

    def refusal(self, order: Order) -> str | None:
        if len(order.legs) != 1 or order.legs[0].asset_class != "stock":
            return "This account trades single stocks and ETFs only."
        if self.book_now.ended_on is not None:
            return "This account is worth nothing and trades no more."
        if order.purpose == "entry" and order.underlying not in self.book_now.costs:
            return "What it costs to trade this stock is not known."
        return None

    def submit(self, order: Order, client_order_id: str, today: date) -> BrokerOrder:
        refusal = self.refusal(order)
        now = self.clock()
        if refusal is None and now >= self.next_open:
            refusal = "Refused: the session this order is for has opened. It is missed."
        if refusal is not None:
            raise OrderRefused(refusal)
        sent = Sent(
            order_id=order_id_of(client_order_id),
            proposal_id=client_order_id,
            order=order,
            at=now,
            for_session=None if order.purpose == "exit" else self.for_session,
        )
        try:
            self.book_now.send(sent)
        except ValueError as exc:
            raise OrderRefused(f"Refused: {exc}") from None
        stop = stop_id(sent.order_id) if order.attached_stop is not None else None
        return BrokerOrder(
            broker_order_id=sent.order_id, status="open", stop_order_id=stop
        )

    def replace_stop(
        self, broker_order_id: str, order: Order, client_order_id: str, today: date
    ) -> BrokerOrder:
        """No strategy here moves a stop, and the day book has no rule for one."""
        raise OrderRefused("Refused: this account moves no stop. The old one stays.")

    def cancel(self, broker_order_id: str) -> bool:
        item = self.book_now.orders.get(broker_order_id)
        if item is not None and item.kind == "stop":
            raise BrokerError("A stop goes only when its position is closed")
        return self.book_now.cancel(broker_order_id)

    def cancel_all(self) -> int:
        """Every open order but the stops, which guard positions."""
        waiting = self.book_now.open("entry", "flatten", "target")
        return sum(self.book_now.cancel(item.order_id) for item in waiting)


def fingerprint(book: DayBook) -> str:
    """The account in one line, to compare two workings-out of it."""
    held = {name: [str(h.quantity), str(h.cost)] for name, h in book.held.items()}
    fills = [[f.fill_id, str(f.quantity), str(f.price)] for f in book.fills]
    orders = [[i.order_id, i.status, str(i.quantity)] for i in book.orders.values()]
    state = {"cash": str(book.cash), "held": held, "fills": fills}
    state["orders"] = sorted(orders)
    marks = {str(day): str(value) for day, value in book.marks.items()}
    return json.dumps(state | {"marks": marks}, sort_keys=True)
