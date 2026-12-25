"""A simulated account that lives from one evening to the next.

Orders are committed after a close and meet the next session's prices. What fills, and
at what price, follows from four numbers a day: open, high, low and close.

- Only an order committed before a session opened can fill in it. An entry or a flatten
  is for one session, named when it is sent. One that comes later than that session's
  open is never filled: late means missed.
- At the open: flattens, then stops and targets the open has already passed, at the open
  and not at their own price, then entries whose limit the open meets.
- During the day a stop comes before a target when both were touched, and an entry that
  fills at its limit can still be stopped out that day, never sold at a target. One that
  opens under its own stop is sold at that open. An entry that adds to a position takes
  its resting target away: the next evening sets one for all of it.
- Every fill pays the stock's declared cost, within its price, as it was known at the
  close before. What costs nobody knows how much is not bought.
- A ticker that passes to another company ends the position at its last close, and every
  order on it: between the two there is no known return.
- A stock held without a price for `GONE_AFTER` sessions in a row trades no more. It is
  sold at its last close, as the backtester does.
- A short is the mirror of all this: it is sold at its limit or better, its stop buys at
  the worse of its price and the open, and its target waits below. It owes the
  dividends, and a declared fee for every night on what it owes (`Margin`).
- Margin is checked after the open, and again when an entry fills during the day, at
  each stock's worst price of the day or at the stop that ends the position before. An
  account under it buys every short back at those prices and enters nothing more that
  day. One worth nothing or less, then or at a close, ends there. Whether a short may be
  opened is judged when it is sent, and at its fill only by what it takes to keep it.
- A short whose stock trades no more is closed at the higher of its last close and what
  it was sold for, so that it never counts as a win.
- A split changes every share, stop, target and limit alike. A dividend is paid in cash
  on what was held the evening before. A stock with no price does not trade, and keeps
  its last close.

`DayBook` is pure: the same orders and the same sessions give the same account, however
often and wherever it is worked out. It reads no clock and no file.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from pydantic import AwareDatetime

from quantflux_exec.broker import Adjustment, Fill, OrderRecord, OrderStatus
from quantflux_exec.models import Frozen, LossSale, Order, Positive

ONE, ZERO = Decimal(1), Decimal(0)
GONE_AFTER = 5
TICK = Decimal("1e-6")


class DayBar(Frozen):
    """One stock's prices as traded, and what happened to its shares before the open."""

    open: Positive
    high: Positive
    low: Positive
    close: Positive
    # New shares for each old one, and cash for each share held.
    split: Positive = ONE
    dividend: Decimal = ZERO
    # What a trade costs a side, in basis points, as known at the close before and at
    # this one. None is not known.
    cost_bps: Decimal | None = None
    next_cost_bps: Decimal | None = None
    # Whether an unbroken series of prices starts here, so that none leads up to it.
    new_series: bool = False


class Margin(Frozen):
    """What an account needs to hold positions, as its broker declares it, and what a
    borrowed share is assumed to cost. Written down when the account opens."""

    # Equity to open a position, as a share of its value.
    initial: Decimal
    # Equity to keep one, by the first row whose price is above the stock's. A long
    # needs a share of its value, a short that or so many dollars a share.
    long: tuple[tuple[Decimal | None, Decimal], ...]
    short: tuple[tuple[Decimal | None, Decimal, Decimal], ...]
    # A night, as a share of what is owed.
    fee: Decimal

    def keeps(self, quantity: Decimal, price: Decimal) -> Decimal:
        """The equity a position needs to stay open at a price."""
        worth = abs(quantity) * price
        if quantity > 0:
            row = next(r for r in self.long if r[0] is None or price < r[0])
            return worth * row[1]
        low = next(r for r in self.short if r[0] is None or price < r[0])
        return max(abs(quantity) * low[1], worth * low[2])

    def opens(self, quantity: Decimal, price: Decimal) -> Decimal:
        """The equity a position needs to be opened at a price."""
        worth = abs(quantity) * price
        return max(worth * self.initial, self.keeps(quantity, price))


class Session(Frozen):
    """A session as it is settled, with every price used. Later corrections stay out."""

    session: date
    opens_at: AwareDatetime
    closes_at: AwareDatetime
    build_id: str
    bars: dict[str, DayBar]


class Sent(Frozen):
    """An order as it was committed."""

    order_id: str
    proposal_id: str
    order: Order
    at: AwareDatetime
    # The session an entry or a flatten is for. A resting exit has none.
    for_session: date | None


def stop_id(order_id: str) -> str:
    """The ID of the stop an entry carries, known before the entry fills."""
    return f"{order_id}-stop"


@dataclass
class Holding:
    # Below zero for a short, and its cost with it.
    quantity: Decimal
    cost: Decimal
    opened_on: date
    last_entry: Decimal
    entries: int = 1
    # Sessions in a row without a price.
    silent: int = 0

    @property
    def average(self) -> Decimal:
        return self.cost / self.quantity


@dataclass
class _Resting:
    """An order the account holds, as it was sent, and the splits since then."""

    order_id: str
    proposal_id: str | None
    kind: str  # entry, flatten, stop or target
    symbol: str
    side: int  # 1 for an order of a long position, -1 of a short one
    sent_quantity: Decimal
    sent_price: Decimal | None
    at: datetime
    for_session: date | None = None
    sent_stop: Decimal | None = None
    status: OrderStatus = "open"
    parent: str | None = None
    # New shares for each share it was sent for.
    split: Decimal = ONE

    @property
    def quantity(self) -> Decimal:
        return self.sent_quantity * self.split

    @property
    def price(self) -> Decimal | None:
        return self.sent_price and self.sent_price / self.split

    def reached(self, price: Decimal) -> bool:
        """Whether a price fills this order: a target at it or past, others up to it."""
        past = (price - self.price) * self.side
        return past >= 0 if self.kind == "target" else past <= 0

    def reached_in(self, bar: DayBar) -> bool:
        """Whether the day's range does."""
        up = (self.kind == "target") == (self.side > 0)
        return self.reached(bar.high if up else bar.low)

    def shrink(self, size: Decimal) -> None:
        self.sent_quantity = size / self.split


def _kind_of(order: Order) -> str:
    """What an order is to this book. It refuses every kind it has no rule for."""
    (leg,) = order.legs
    if leg.asset_class != "stock":
        raise ValueError("The day book holds stocks only")
    kinds = {
        ("entry", "limit"): "entry",
        ("flatten", "market"): "flatten",
        ("exit", "limit"): "target",
    }
    kind = kinds.get((order.purpose, order.order_type))
    if kind is None:
        raise ValueError("The day book does not take this kind of order")
    return kind


@dataclass
class DayBook:
    cash: Decimal
    # None for an account that holds no shorts.
    margin: Margin | None = None
    held: dict[str, Holding] = field(default_factory=dict)
    closes: dict[str, Decimal] = field(default_factory=dict)
    # When each of those closes was.
    closed_at: dict[str, datetime] = field(default_factory=dict)
    # The last known cost of trading each stock, in basis points a side.
    costs: dict[str, Decimal] = field(default_factory=dict)
    orders: dict[str, _Resting] = field(default_factory=dict)
    fills: list[Fill] = field(default_factory=list)
    changes: list[Adjustment] = field(default_factory=list)
    losses: list[LossSale] = field(default_factory=list)
    day_trades: list[date] = field(default_factory=list)
    # Positions that ended without the strategy's wish: by a stop, a margin or a stock
    # that trades no more.
    stopped: list[tuple[date, str]] = field(default_factory=list)
    # Equity at each close, by session.
    marks: dict[date, Decimal] = field(default_factory=dict)
    last: Session | None = None
    # Times the margin failed, and the day the account was worth nothing.
    forced: list[date] = field(default_factory=list)
    ended_on: date | None = None

    # Orders -------------------------------------------------------------------

    def send(self, sent: Sent) -> None:
        """Take an order. Whether it was in time is judged when its session comes."""
        order = sent.order
        if sent.order_id in self.orders:
            raise ValueError("That order is already in the book")
        kind = _kind_of(order)
        (leg,) = order.legs
        side = leg.sign if kind == "entry" else -leg.sign
        if side < 0 and self.margin is None:
            raise ValueError("This account sells nothing short")
        if kind != "target" and sent.for_session is None:
            raise ValueError("An entry or a flatten names the session it is for")
        target = None if kind == "target" else sent.for_session
        settled = self.last is not None and target and target <= self.last.session
        self.orders[sent.order_id] = _Resting(
            order_id=sent.order_id,
            proposal_id=sent.proposal_id,
            kind=kind,
            symbol=order.underlying,
            side=side,
            sent_quantity=order.quantity,
            sent_price=order.limit_price,
            at=sent.at,
            for_session=target,
            status="cancelled" if settled else "open",
            sent_stop=order.attached_stop,
        )

    def cancel(self, order_id: str) -> bool:
        item = self.orders.get(order_id)
        if item is None or item.status != "open":
            return False
        item.status = "cancelled"
        return True

    def open(self, *kinds: str) -> list[_Resting]:
        return [
            item
            for item in self.orders.values()
            if item.status == "open" and (not kinds or item.kind in kinds)
        ]

    @property
    def equity(self) -> Decimal:
        worth = (item.quantity * self.closes[name] for name, item in self.held.items())
        return self.cash + sum(worth, ZERO)

    @property
    def free_cash(self) -> Decimal:
        """Cash that is the account's own: what a short was sold for is owed."""
        owed = (item.quantity * self.closes[name] for name, item in self._shorts())
        return self.cash + sum(owed, ZERO)

    def _shorts(self) -> list[tuple[str, Holding]]:
        return [(name, item) for name, item in self.held.items() if item.quantity < 0]

    # A session ----------------------------------------------------------------

    def settle(self, session: Session) -> None:
        """Take the account through one session, from before its open to its close."""
        if self.last is not None and session.session <= self.last.session:
            raise ValueError("Sessions are settled once, in order")
        self._day, self._opens_at = session.session, session.opens_at
        self._late(session)
        self._moment = session.opens_at - timedelta(minutes=2)
        self._pay_the_lender(session)
        for symbol, bar in sorted(session.bars.items()):
            if bar.new_series:
                self._end_series(symbol)
            if bar.cost_bps is not None:
                self.costs[symbol] = bar.cost_bps
            self._change_shares(symbol, bar, session)
        self._moment = session.opens_at
        self._at_the_open(session.bars)
        self._moment = session.opens_at + (session.closes_at - session.opens_at) / 2
        self._check_margin(session.bars)
        if self._during_the_day(session.bars):
            self._check_margin(session.bars)  # the high came after a short was sold
        self._moment = session.closes_at
        self._gone(session.bars)
        self._close(session)
        if self.margin is not None and self.equity <= 0:
            self._end()
        self.marks[session.session] = self.equity
        self.last = session

    def _close(self, session: Session) -> None:
        """Take the day's last prices, and what a trade costs after it."""
        for symbol, bar in session.bars.items():
            self.closes[symbol] = bar.close
            self.closed_at[symbol] = session.closes_at
            if bar.next_cost_bps is not None:
                self.costs[symbol] = bar.next_cost_bps
        for item in self.open("entry", "flatten"):
            if item.for_session <= session.session:
                item.status = "cancelled"

    # Shorts ---------------------------------------------------------------------

    def _pay_the_lender(self, session: Session) -> None:
        if self.last is None or self.margin is None:
            return
        nights = (session.session - self.last.session).days
        owed = -sum((h.quantity * self.closes[n] for n, h in self._shorts()), ZERO)
        self.cash -= owed * self.margin.fee * nights

    def _worst(self, symbol: str, holding: Holding, bar: DayBar | None) -> Decimal:
        """The worst price a position sees in a day, or the stop that ends it before."""
        if bar is None:
            return self._last_known(symbol, holding)
        stops = [i.price for i in self.open("stop") if i.symbol == symbol]
        if holding.quantity < 0:
            return min([bar.high, *([max(stops)] if stops else [])])
        return max([bar.low, *([min(stops)] if stops else [])])

    def _last_known(self, symbol: str, holding: Holding) -> Decimal:
        """The last close, where nothing trades. For a short never one that is a win."""
        if holding.quantity > 0:
            return self.closes[symbol]
        return max(self.closes[symbol], holding.average)

    def _check_margin(self, bars: Mapping[str, DayBar]) -> None:
        """Buy every short back when the day's worst moment breaks the margin."""
        if not self._shorts():
            return
        worst = {n: self._worst(n, h, bars.get(n)) for n, h in self.held.items()}
        equity, needed = self.cash, ZERO
        for name, holding in self.held.items():
            equity += holding.quantity * worst[name]
            needed += self.margin.keeps(holding.quantity, worst[name])
        if equity >= needed:
            return
        self.forced.append(self._day)
        for item in self.open("entry"):
            item.status = "cancelled"
        for name, holding in self._shorts():
            self.stopped.append((self._day, name))
            order_id = f"margin-{name}"
            self._reduce(order_id, name, holding, abs(holding.quantity), worst[name])
        owned = (h.quantity * worst[n] for n, h in self.held.items())
        if self.cash + sum(owned, ZERO) <= 0:
            self._end()

    def _end(self) -> None:
        """The account is worth nothing, and takes no order again."""
        self.cash, self.held, self.ended_on = ZERO, {}, self._day
        for item in self.open():
            item.status = "cancelled"

    def _gone(self, bars: Mapping[str, DayBar]) -> None:
        """Sell what has had no price for so long that it trades no more."""
        for symbol, holding in list(self.held.items()):
            holding.silent = 0 if symbol in bars else holding.silent + 1
            if holding.silent == GONE_AFTER:
                self._end_series(symbol)

    def _end_series(self, symbol: str) -> None:
        """Sell at the last close known, and take every order on the stock away."""
        holding = self.held.get(symbol)
        if holding is not None:
            size, last = abs(holding.quantity), self._last_known(symbol, holding)
            self.stopped.append((self._day, symbol))
            self._reduce(f"gone-{symbol}", symbol, holding, size, last)
        for item in self.open():
            if item.symbol == symbol:
                item.status = "cancelled"
        self.costs.pop(symbol, None)

    def _late(self, session: Session) -> None:
        for item in self.open("entry", "flatten"):
            if item.for_session == session.session and item.at >= session.opens_at:
                item.status = "cancelled"

    def _due(self, kind: str, bars: Mapping[str, DayBar]) -> list[_Resting]:
        """Open orders of a kind that this session can fill."""
        return [
            item
            for item in self.open(kind)
            if item.symbol in bars
            and item.for_session in (None, self._day)
            and item.at < self._opens_at
        ]

    def _change_shares(self, symbol: str, bar: DayBar, session: Session) -> None:
        holding = self.held.get(symbol)
        before = holding.quantity if holding is not None else ZERO
        if bar.split != ONE:
            if holding is not None:
                holding.quantity = before * bar.split
                holding.last_entry /= bar.split
                self.changes.append(
                    Adjustment(
                        adjustment_id=f"{session.session}-{symbol}",
                        kind="split",
                        from_instrument=symbol,
                        to_instrument=symbol,
                        removed=before,
                        added=holding.quantity,
                        at=session.opens_at - timedelta(minutes=1),
                    )
                )
            if symbol in self.closes:
                self.closes[symbol] /= bar.split
            for item in self.open():
                if item.symbol == symbol:
                    item.split *= bar.split
        # For each share held the evening before, as the warehouse counts it.
        self.cash += before * bar.dividend

    def _at_the_open(self, bars: Mapping[str, DayBar]) -> None:
        for symbol in self.held.keys() & bars.keys():
            self.closes[symbol] = bars[symbol].open  # what is owed is known by now
        for item in self._due("flatten", bars):
            self._leave(item, bars[item.symbol].open)
        for kind in ("stop", "target"):
            for item in self._due(kind, bars):
                if item.reached(bars[item.symbol].open):
                    self._leave(item, bars[item.symbol].open)
        for item in self._due("entry", bars):
            opened = bars[item.symbol].open
            if item.reached(opened):
                stop = self._enter(item, opened)
                if stop is not None and stop.reached(opened):
                    self._leave(stop, opened)  # it opened past its own stop

    def _during_the_day(self, bars: Mapping[str, DayBar]) -> bool:
        """Work the orders at rest. Whether an entry filled and its position stays."""
        stays = False
        for item in self.open("stop"):
            if item.symbol in bars and item.reached_in(bars[item.symbol]):
                self._leave(item, item.price)
        for item in self._due("target", bars):
            if item.reached_in(bars[item.symbol]):
                self._leave(item, item.price)
        for item in self._due("entry", bars):
            if item.reached_in(bars[item.symbol]):
                stop = self._enter(item, item.price)
                if stop is not None and stop.reached_in(bars[item.symbol]):
                    self._leave(stop, stop.price)
                stays = stays or item.symbol in self.held
        return stays

    # Fills --------------------------------------------------------------------

    def _fill(self, order_id: str, symbol: str, quantity: Decimal, price: Decimal):
        """Record a fill at a price that holds its cost. Returns the money moved."""
        sign = 1 if quantity > 0 else -1
        paid = (price * (1 + sign * self.costs[symbol] / 10_000)).quantize(TICK)
        self._moment += timedelta(microseconds=1)
        self.fills.append(
            Fill(
                fill_id=f"{order_id}@{self._day}",
                broker_order_id=order_id,
                instrument=symbol,
                quantity=quantity,
                price=paid,
                filled_at=self._moment,
            )
        )
        self.cash -= quantity * paid
        return paid

    def _enter(self, item: _Resting, price: Decimal) -> _Resting | None:
        """Buy, and rest the stop the entry carried."""
        if self.ended_on is not None or not self._affords(item, price):
            item.status = "rejected"
            return None
        size = item.side * item.quantity
        paid = self._fill(item.order_id, item.symbol, size, price)
        item.status = "filled"
        holding = self.held.get(item.symbol)
        if holding is None:
            self.closes[item.symbol] = price  # until the session's own close
            self.held[item.symbol] = Holding(size, size * paid, self._day, price)
        else:
            holding.quantity += size
            holding.cost += size * paid
            holding.last_entry = price
            holding.entries += 1
            holding.opened_on = self._day
            for target in self.open("target"):  # it was for the smaller position
                if target.symbol == item.symbol:
                    target.status = "cancelled"
        if item.sent_stop is None:
            return None
        stop = _Resting(
            order_id=stop_id(item.order_id),
            proposal_id=None,
            kind="stop",
            symbol=item.symbol,
            side=item.side,
            sent_quantity=item.sent_quantity,
            sent_price=item.sent_stop,
            at=item.at,
            parent=item.order_id,
            split=item.split,
        )
        self.orders[stop.order_id] = stop
        return stop

    def _affords(self, item: _Resting, price: Decimal) -> bool:
        """Whether a purchase has its money, and a short the margin to be kept."""
        cost, holding = self.costs.get(item.symbol), self.held.get(item.symbol)
        if cost is None:
            return False
        if holding is not None and holding.quantity * item.side < 0:
            return False  # one stock is held one way
        if item.side > 0:
            return item.quantity * price * (1 + cost / 10_000) <= self.free_cash
        kept = (
            self.margin.keeps(h.quantity, self.closes[n]) for n, h in self.held.items()
        )
        adds = self.margin.keeps(-item.quantity, price)
        return sum(kept, adds) <= self.equity

    def _leave(self, item: _Resting, price: Decimal) -> None:
        """Sell what an order asks for, and never more than is held."""
        holding = self.held.get(item.symbol)
        if holding is None or item.status != "open":
            item.status = "cancelled" if item.status == "open" else item.status
            return
        size = min(item.quantity, abs(holding.quantity))
        item.shrink(size)
        item.status = "filled"
        if item.kind == "stop":
            self.stopped.append((self._day, item.symbol))
        self._reduce(item.order_id, item.symbol, holding, size, price)

    def _reduce(
        self,
        order_id: str,
        symbol: str,
        holding: Holding,
        size: Decimal,
        price: Decimal,
    ) -> None:
        side = 1 if holding.quantity > 0 else -1
        released = holding.cost * size / abs(holding.quantity)
        paid = self._fill(order_id, symbol, -side * size, price)
        if side * size * paid < released:
            self.losses.append(LossSale(underlying=symbol, sold_on=self._day))
        if holding.opened_on == self._day:
            self.day_trades.append(self._day)
        holding.cost -= released
        holding.quantity -= side * size
        if holding.quantity == 0:
            del self.held[symbol]
        self._fit(symbol)

    def _fit(self, symbol: str) -> None:
        """No resting exit may sell more than is held. With nothing left, all go."""
        left = abs(self.held[symbol].quantity) if symbol in self.held else ZERO
        for item in self.open("stop", "target"):
            if item.symbol == symbol and item.quantity > left:
                if left and item.kind == "stop":
                    item.shrink(left)
                else:
                    item.status = "cancelled"

    # What a broker shows ------------------------------------------------------

    def records(self) -> tuple[OrderRecord, ...]:
        return tuple(_record(item) for item in self.orders.values())


def _record(item: _Resting) -> OrderRecord:
    sign = item.side if item.kind == "entry" else -item.side
    return OrderRecord(
        broker_order_id=item.order_id,
        client_order_id=item.proposal_id,
        status=item.status,
        quantities={item.symbol: sign * item.sent_quantity},
        limit_price=item.sent_price if item.kind in ("entry", "target") else None,
        stop_price=item.sent_price if item.kind == "stop" else None,
        submitted_at=item.at,
        attached_to=item.parent,
        split=item.split,
    )


def rebuild(
    cash: Decimal,
    sent: Iterable[Sent],
    cancelled: Iterable[tuple[datetime, str]],
    sessions: Iterable[Session],
    margin: Margin | None = None,
) -> DayBook:
    """The account that these orders and these sessions make."""
    book = DayBook(cash=cash, margin=margin)
    steps = [(item.at, 0, item) for item in sent]
    steps += [(at, 1, order_id) for at, order_id in cancelled]
    steps.sort(key=lambda step: step[:2])
    for session in sorted(sessions, key=lambda item: item.session):
        while steps and steps[0][0] < session.opens_at:
            _take(book, steps.pop(0)[2])
        book.settle(session)
    for step in steps:
        _take(book, step[2])
    return book


def _take(book: DayBook, step: Sent | str) -> None:
    if isinstance(step, Sent):
        book.send(step)
    else:
        book.cancel(step)
