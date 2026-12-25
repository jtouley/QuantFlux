"""From a decision to orders, and the same strategy run over past days.

`evening_orders` turns what a strategy wants into orders the gate can judge. The loop
sends them through the gateway; `backtest` hands them straight to the same day book. A
backtest here and a loop over the same bars therefore make the same trades, unless the
gate refuses one (tested in `test_loop`).

An entry is a limit at the close plus the room the owner's limits allow, good for the
next session only. It is sized in whole shares and paid from cash held now, never from
a sale still to come: a swap sells one day and buys the next, whole.
"""

from collections.abc import Iterable, Mapping
from datetime import date
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import NamedTuple

from quantflux_exec.daybook import DayBook, Margin, Sent, Session
from quantflux_exec.models import Leg, Order
from quantflux_research.decide import Held, Plan, Rule, View, next_session
from quantflux_research.features import Bars
from quantflux_research.shorting import shorting

CENT = Decimal("0.01")
PENNY_TICK = Decimal("0.0001")
# With this much of its part at hand, an entry does not wait for tonight's sales.
NEARLY = Decimal("0.9")


class Terms(NamedTuple):
    """What every order of one account carries."""

    strategy_id: str
    account_alias: str
    # How far over the close an entry may pay, in percent (the gate's own limit).
    room_pct: Decimal


class Evening(NamedTuple):
    cancel: tuple[str, ...]
    orders: tuple[Order, ...]


def tick(price: Decimal, rounding: str = ROUND_DOWN) -> Decimal:
    """A price US stocks trade in, rounded down unless told otherwise."""
    return price.quantize(CENT if price >= 1 else PENNY_TICK, rounding=rounding)


def margin_rules() -> Margin:
    """The declared margin and borrow fee, as the day book writes them down."""
    rules = shorting()

    def exact(value: float) -> Decimal:
        return Decimal(str(value))

    return Margin(
        initial=exact(rules.initial_margin),
        long=tuple(
            (row.under and exact(row.under), exact(row.share))
            for row in rules.long_maintenance
        ),
        short=tuple(
            (row.under and exact(row.under), exact(row.dollars), exact(row.share))
            for row in rules.short_maintenance
        ),
        fee=exact(rules.judge_fee) / rules.borrow_fee_days,
    )


def view_of(
    book: DayBook,
    bars: Bars,
    day: date,
    memory: tuple[str, ...] | None,
    decided_on: date | None,
) -> View:
    """The account and the prices as they were known at a close."""
    known = bars.until(day)
    held = {
        name: Held(
            item.opened_on, float(item.last_entry), item.entries, item.quantity < 0
        )
        for name, item in book.held.items()
    }
    traded = {
        name: float(book.closes[name])
        for name in book.closes
        if known.on(name, day) is not None
    }
    stopped = {
        name for on, name in book.stopped if decided_on is None or on > decided_on
    }
    return View(day, known, held, traded, stopped, memory, decided_on)


def _order(
    terms: Terms, symbol: str, side: str, *, opens: bool = False, **fields: object
) -> Order:
    leg = Leg(asset_class="stock", side=side, effect="open" if opens else "close")
    base = {
        "strategy_id": terms.strategy_id,
        "account_alias": terms.account_alias,
        "underlying": symbol,
        "legs": (leg,),
        "source": "runner",
    }
    return Order.model_validate(base | fields)


def _margin_left(book: DayBook) -> Decimal:
    """Equity that no position held tonight needs, by what opening it would take."""
    taken = (
        book.margin.opens(h.quantity, book.closes[n]) for n, h in book.held.items()
    )
    return book.equity - sum(taken, Decimal(0))


class _Purse:
    """What is left to spend tonight, as entry follows entry."""

    def __init__(self, plan: Plan, book: DayBook) -> None:
        self.book, self.cash, self.spare = book, book.free_cash, _margin_left(book)
        self.swaps = bool(plan.sell)
        needed = sum(
            (self._part(share) * self._needs(name, share) for name, share in plan.buy),
            Decimal(0),
        )
        # As the backtester: all are made smaller alike where the margin is short.
        self.fit = min(Decimal(1), self.spare / needed) if needed else Decimal(1)

    def _part(self, share: float) -> Decimal:
        return self.book.equity * abs(Decimal(str(share)))

    def _needs(self, symbol: str, share: float) -> Decimal:
        """Equity to open a position, for each dollar of it."""
        price = self.book.closes.get(symbol)
        if price is None or symbol not in self.book.costs:
            return Decimal(0)  # it is not entered
        return self.book.margin.opens(Decimal(1 if share > 0 else -1), price) / price

    def wanted(self, share: float) -> tuple[Decimal, Decimal]:
        """The money a stock should have, and what the margin leaves of it."""
        return self._part(share), self._part(share) * self.fit

    def shares(self, side: int, share: float, worst: Decimal) -> Decimal:
        """How many shares fit the part wanted, the cash and the margin, costs paid.

        None at all when most of the money comes free only tomorrow, by what leaves
        tonight: the stock is then bought whole.
        """
        wanted, fits = self.wanted(share)
        needs = self.book.margin.opens(Decimal(side), worst) / worst
        money = min(fits, self.spare / needs, self.cash if side > 0 else wanted)
        if self.swaps and money < wanted * NEARLY:
            return Decimal(0)
        shares = (money / worst).to_integral_value(rounding=ROUND_DOWN)
        if shares < 1:
            return Decimal(0)
        self.spare -= shares * worst * needs
        if side > 0:
            self.cash -= shares * worst
        return shares


def _entry(
    symbol: str, share: float, purse: _Purse, rule: Rule, terms: Terms
) -> Order | None:
    book = purse.book
    fresh = book.closed_at.get(symbol) == book.last.closes_at
    if not fresh or symbol not in book.costs:
        return None
    side, close = (1 if share > 0 else -1), book.closes[symbol]
    room = close * terms.room_pct / 100
    limit = tick(close + side * room, ROUND_DOWN if side > 0 else ROUND_UP)
    # What a share takes at the worst price it can be had for: a short's is higher.
    worst = (limit if side > 0 else close + room) * (1 + book.costs[symbol] / 10_000)
    shares = purse.shares(side, share, worst)
    if limit <= 0 or shares < 1:
        return None
    return _order(
        terms,
        symbol,
        "buy" if side > 0 else "sell",
        opens=True,
        quantity=shares,
        order_type="limit",
        limit_price=limit,
        attached_stop=_stop(rule, limit, side),
        purpose="entry",
    )


def _entries(plan: Plan, rule: Rule, book: DayBook, terms: Terms) -> list[Order]:
    purse = _Purse(plan, book)
    found = [_entry(name, share, purse, rule, terms) for name, share in plan.buy]
    return [order for order in found if order is not None]


def _stop(rule: Rule, limit: Decimal, side: int) -> Decimal | None:
    away = rule.stop_pct if side > 0 else rule.short_stop_pct
    if away is None:
        return None
    return tick(limit * (1 - side * Decimal(str(away)) / 100))


def _targets(
    rule: Rule, book: DayBook, leaving: Iterable[str], terms: Terms
) -> tuple[list[str], list[Order]]:
    """One target for each position that stays, for all of it. An old one makes way."""
    resting = {item.symbol: item for item in book.open("target")}
    gone, found = [], []
    for symbol, holding in sorted(book.held.items()):
        if rule.target_pct is None or symbol in set(leaving):
            continue
        price = tick(holding.average * (1 + Decimal(str(rule.target_pct)) / 100))
        # The close may be past it already, and the gate lets no sale ask much less.
        least = book.closes[symbol] * (1 - terms.room_pct / 100)
        price = max(price, tick(least, ROUND_UP))
        old = resting.get(symbol)
        if old and (old.quantity, tick(old.price)) == (holding.quantity, price):
            continue
        if old:
            gone.append(old.order_id)
        found.append(
            _order(
                terms,
                symbol,
                "sell",
                quantity=holding.quantity,
                order_type="limit",
                limit_price=price,
                purpose="exit",
            )
        )
    return gone, found


def evening_orders(plan: Plan, rule: Rule, book: DayBook, terms: Terms) -> Evening:
    """The orders of one evening: what leaves, what enters, then the targets."""
    leaves = [
        _order(
            terms,
            symbol,
            "sell" if book.held[symbol].quantity > 0 else "buy",
            quantity=abs(book.held[symbol].quantity),
            order_type="market",
            purpose="flatten",
        )
        for symbol in plan.sell
        if symbol in book.held
    ]
    entries = _entries(plan, rule, book, terms)
    old, targets = _targets(rule, book, plan.sell, terms)
    if plan.sell:  # a target of a position that leaves would sell it twice
        leaving = set(plan.sell)
        old += [i.order_id for i in book.open("target") if i.symbol in leaving]
    return Evening(tuple(old), (*leaves, *entries, *targets))


def backtest(
    rule: Rule,
    bars: Bars,
    days: Mapping[date, Session],
    cash: Decimal,
    terms: Terms,
) -> DayBook:
    """A strategy over past sessions, through the loop's own decision and day book.

    It decides after the first session and has nothing to settle in it.
    """
    book = DayBook(cash=cash, margin=margin_rules())
    memory: tuple[str, ...] | None = None
    since: date | None = None
    for number, (day, session) in enumerate(sorted(days.items())):
        book.settle(session)
        plan = rule.plan(view_of(book, bars, day, memory, since))
        evening = evening_orders(plan, rule, book, terms)
        for order_id in evening.cancel:
            book.cancel(order_id)
        for place, order in enumerate(evening.orders):
            sent = Sent(
                order_id=f"{number:05}-{place:03}",
                proposal_id=f"{number:05}-{place:03}",
                order=order,
                at=session.closes_at,
                for_session=None if order.purpose == "exit" else next_session(day),
            )
            book.send(sent)
        memory, since = plan.memory, day
    return book
