"""The risk gate: pure functions, one per check, over an order and a context.

Nothing here reads a clock, a file or a broker. The server builds the context,
and the same order with the same context always gets the same verdicts. Checks
fail closed: a missing quote, delta, regime or strategy is a failure.
"""

from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import AwareDatetime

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
    Portfolio,
    Position,
    Quote,
    ReconciliationState,
    Regime,
    RiskLimits,
    StoplossGuardLimits,
    StopOut,
    Strategy,
    instrument_key,
    order_quantities,
)
from quantflux_exec.options import capped as _capped
from quantflux_exec.options import intrinsic as _intrinsic
from quantflux_exec.options import read_key

CLOCK_SKEW_SECONDS = 5
# Longer than any run of days the market has been closed in living memory.
LONGEST_CLOSURE_SECONDS = 7 * 24 * 3600
HUNDRED = Decimal(100)


class Check(Frozen):
    name: str
    status: Literal["pass", "warn", "fail"]
    detail: str


class RestingStop(Frozen):
    """An open stop that an order would take the place of."""

    broker_order_id: str
    instrument: str
    # What it would trade, signed: negative sells.
    quantity: Decimal
    stop_price: Decimal
    # A part of it has filled: the broker replaces no such stop.
    part_filled: bool = False


class GateContext(Frozen):
    now: AwareDatetime
    # When the market last closed, for orders that wait for the next open.
    closed_since: AwareDatetime | None
    limits: RiskLimits
    strategy: Strategy | None
    portfolio: Portfolio
    quotes: dict[str, Quote]
    borrow: dict[str, Borrow]
    # How many times each underlying moves what it follows. One left out is not known.
    leverage: dict[str, Decimal]
    regime: Regime | None
    orders_today: int
    day_trades_5d: dict[BrokerName, int]
    loss_sales: tuple[LossSale, ...]
    kill_switch: bool
    # None means the brokers' open orders are not known, which fails every close.
    open_orders: tuple[OpenOrder, ...] | None
    # The ledger's history. None means it could not be read, which fails entries.
    last_exits: dict[str, AwareDatetime] | None
    stop_outs: tuple[StopOut, ...] | None
    reconciliation: ReconciliationState | None
    # The stop this order says it moves, and what the broker shows of it: None when it
    # shows no such stop at rest.
    moves: str | None = None
    moved_stop: RestingStop | None = None


def _pass(name: str, detail: str = "Within limits") -> Check:
    return Check(name=name, status="pass", detail=detail)


def _fail(name: str, detail: str) -> Check:
    return Check(name=name, status="fail", detail=detail)


def _worst(name: str, checks: list[Check]) -> Check:
    rank = {"pass": 0, "warn": 1, "fail": 2}
    status = max((check.status for check in checks), key=rank.__getitem__)
    return Check(
        name=name, status=status, detail="; ".join(check.detail for check in checks)
    )


def _cap(
    name: str, amount: Decimal, limit_pct: Decimal, ctx: GateContext, label: str
) -> Check:
    """Compare an amount, as a share of equity, with a percentage limit."""
    equity = ctx.portfolio.equity
    if equity <= 0:
        return _fail(name, "Equity is not positive")
    used = amount / equity * HUNDRED
    detail = f"{label} is {used:.2f}% of equity against a limit of {limit_pct}%"
    if used > limit_pct:
        return _fail(name, detail)
    if used >= limit_pct * ctx.limits.near_limit_fraction:
        return Check(name=name, status="warn", detail=detail)
    return _pass(name, detail)


def trading_date(ctx: GateContext) -> date:
    return ctx.now.astimezone(EXCHANGE_TIME).date()


def units(order: Order, leg: Leg) -> Decimal:
    return leg.ratio * order.quantity


def leg_quote(order: Order, leg: Leg, ctx: GateContext) -> Quote | None:
    return ctx.quotes.get(instrument_key(order.underlying, leg.option))


def _held(order: Order, leg: Leg, ctx: GateContext) -> list[Position]:
    key = instrument_key(order.underlying, leg.option)
    return [position for position in ctx.portfolio.positions if position.key == key]


def route(order: Order, ctx: GateContext) -> BrokerName | None:
    """The broker an order goes to, or None when no configured broker fits.

    Routing follows the instrument. Closing orders go to the broker that holds
    the position. Paper mode sends every entry to Alpaca.
    """
    broker: BrokerName
    if order.purpose != "entry":
        holders = {
            position.broker for leg in order.legs for position in _held(order, leg, ctx)
        }
        if len(holders) != 1:
            return None
        broker = holders.pop()
    elif ctx.limits.mode == "paper" or len(order.legs) > 1 or _is_short_stock(order):
        broker = "alpaca"
    else:
        broker = "robinhood"
    return broker if broker in ctx.limits.accounts else None


def _is_short_stock(order: Order) -> bool:
    return any(leg.asset_class == "stock" and leg.side == "sell" for leg in order.legs)


def order_notional(order: Order, ctx: GateContext) -> Decimal | None:
    """Gross market value of every leg at its quote."""
    total = Decimal(0)
    for leg in order.legs:
        quote = leg_quote(order, leg, ctx)
        if quote is None:
            return None
        total += units(order, leg) * leg.multiplier * quote.price
    return total


def order_exposure(order: Order, ctx: GateContext) -> Decimal | None:
    """Signed delta-adjusted notional the order adds to its underlying."""
    underlying = ctx.quotes.get(order.underlying)
    if underlying is None:
        return None
    total = Decimal(0)
    for leg in order.legs:
        delta = Decimal(1)
        if leg.option is not None:
            quote = leg_quote(order, leg, ctx)
            if quote is None or quote.delta is None:
                return None
            delta = quote.delta
        total += leg.sign * units(order, leg) * leg.multiplier * delta
    return total * underlying.price


def _position_exposure(position: Position, underlying_price: Decimal) -> Decimal:
    delta = Decimal(1)
    if position.option is not None:
        worst = Decimal(1) if position.option.right == "call" else Decimal(-1)
        delta = worst if position.delta is None else position.delta
    return position.quantity * position.multiplier * delta * underlying_price


def leverage_of(symbol: str, ctx: GateContext) -> Decimal | None:
    """How many times a symbol counts: the owner's word, else its listing name."""
    return ctx.limits.leverage.get(symbol, ctx.leverage.get(symbol))


def _leveraged(positions: Iterable[Position], ctx: GateContext) -> Decimal | None:
    """Gross value of positions, a 3x fund three times. None if one is not known."""
    total = Decimal(0)
    for position in positions:
        times = leverage_of(position.underlying, ctx)
        if times is None:
            return None
        total += abs(position.value) * times
    return total


def check_leverage(order: Order, ctx: GateContext) -> Check:
    """Every fund's leverage is known before an entry, those already held included."""
    name = "leverage"
    if order.purpose != "entry":
        return _pass(name, "Closing orders do not wait for it")
    symbols = {order.underlying} | {p.underlying for p in ctx.portfolio.positions}
    unknown = sorted(s for s in symbols if leverage_of(s, ctx) is None)
    if unknown:
        return _fail(
            name,
            f"How leveraged {', '.join(unknown)} is, is not known: the broker gives no "
            "name, or one that hints at leverage without a number. The owner sets it "
            "under leverage in the risk limits.",
        )
    times = leverage_of(order.underlying, ctx)
    if times > 1:
        detail = f"{order.underlying} moves {times:f} times what it follows each day"
        text = f"{detail}, and counts {times:f} times against the limits"
        return Check(name=name, status="warn", detail=text)
    return _pass(name, "Counts once")


def premium_at_risk(order: Order) -> Decimal | None:
    """The most an option entry can lose at expiry, from its own legs.

    Zero for orders that buy no option: covered calls and cash-secured puts
    risk stock or cash, which the cover and position checks measure. None when
    there is no limit price or the legs leave the loss unbounded.
    """
    longs = [leg for leg in order.legs if leg.option and leg.side == "buy"]
    if not longs:
        # One sold option is covered or refused. Several at once are no such thing.
        return Decimal(0) if len(order.legs) == 1 else None
    if order.limit_price is None:
        return None
    legs = [leg for leg in order.legs if leg.option]
    calls = sum(leg.sign * leg.ratio for leg in legs if leg.option.right == "call")
    if calls < 0:
        return None
    worst = min(
        sum(leg.sign * leg.ratio * _intrinsic(leg.option, spot) for leg in legs)
        for spot in [Decimal(0), *(leg.option.strike for leg in legs)]
    )
    loss = order.limit_price - worst
    return max(Decimal(0), loss) * HUNDRED * order.quantity


def max_loss(order: Order) -> Decimal | None:
    """Worst-case loss of an entry, or None when it is not defined by the order."""
    if order.purpose != "entry" or _is_short_stock(order):
        return None
    first = order.legs[0]
    if first.option and len(order.legs) == 1 and first.side == "sell":
        if first.option.right == "call" or order.limit_price is None:
            return None  # the shares that cover it lose what shares lose
        return units(order, first) * HUNDRED * (first.option.strike - order.limit_price)
    if first.option:
        return premium_at_risk(order)
    if order.limit_price is None:
        return None
    return order.quantity * order.legs[0].ratio * order.limit_price


def check_kill_switch(order: Order, ctx: GateContext) -> Check:
    name = "kill_switch"
    if ctx.kill_switch and order.purpose == "entry":
        return _fail(name, "The kill switch is on. The owner must clear it.")
    return _pass(name, "Kill switch is off or the order reduces risk")


def check_reconciliation(order: Order, ctx: GateContext) -> Check:
    """Entries wait while our order log and the broker's disagree, or may.

    The age runs from the last reconciliation. Before the first one it runs from
    the ledger's first order or fill, so a new ledger can trade for one full
    period, and a ledger with neither has nothing to reconcile.
    """
    name = "reconciliation"
    if order.purpose != "entry":
        return _pass(name, "Closing orders do not wait for reconciliation")
    state = ctx.reconciliation
    if state is None:
        return _fail(name, "The ledger's reconciliation records cannot be read")
    if state.unacknowledged:
        return _fail(
            name,
            f"Reconciliation {state.unacknowledged[0]} found differences with the "
            "broker. The owner must review and acknowledge them.",
        )
    since = state.last_run_at or state.first_activity_at
    if since is None:
        return _pass(name, "The ledger holds no order to reconcile")
    limit = Decimal(ctx.limits.reconciliation.max_age_hours)
    seconds = Decimal((ctx.now - since).total_seconds())
    age = seconds / 3600
    start = "Last reconciled" if state.last_run_at else "Never reconciled; first order"
    detail = f"{start} {age:.1f} hours ago against {limit} hours"
    if not -CLOCK_SKEW_SECONDS <= seconds <= limit * 3600:
        return _fail(name, detail)
    if age >= limit * ctx.limits.near_limit_fraction:
        return Check(name=name, status="warn", detail=detail)
    return _pass(name, detail)


def check_account(order: Order, ctx: GateContext) -> Check:
    name = "account"
    broker = route(order, ctx)
    if broker is None:
        return _fail(name, "No configured broker account fits this order")
    if ctx.limits.accounts[broker] != order.account_alias:
        return _fail(name, f"Orders routed to {broker} must use its QuantFlux account")
    return _pass(name, f"Routes to {broker} as {order.account_alias}")


def _open_quantity(resting: OpenOrder, order: Order, leg: Leg) -> Decimal:
    """What a resting order would still trade on this leg's instrument and side."""
    key = instrument_key(order.underlying, leg.option)
    return max(Decimal(0), resting.remaining.get(key, Decimal(0)) * leg.sign)


def rivals(order: Order, ctx: GateContext) -> tuple[OpenOrder, ...]:
    """Resting orders that would close the same position as this closing order.

    Any order that trades against the position counts, one placed by hand
    included. The stop an entry carried does not: the broker keeps it within the
    position.
    """
    if order.purpose == "entry" or ctx.open_orders is None:
        return ()
    holders = {held.broker for leg in order.legs for held in _held(order, leg, ctx)}
    return tuple(
        resting
        for resting in ctx.open_orders
        if not resting.attached
        and resting.broker in holders
        and any(_open_quantity(resting, order, leg) for leg in order.legs)
    )


def check_closes_position(order: Order, ctx: GateContext) -> Check:
    """An exit or flatten may only shrink a position that exists.

    Exits that rest already have a claim on the position, so an exit must fit in
    what they leave. A flatten may take the whole of it: the gateway cancels its
    rivals before it sends one.
    """
    name = "closes_position"
    if order.purpose == "entry":
        return _pass(name, "Not a closing order")
    if ctx.open_orders is None:
        return _fail(name, "Open orders are not known, so a close could go past flat")
    resting = rivals(order, ctx)
    ids = ", ".join(item.broker_order_id for item in resting)
    for leg in order.legs:
        held = sum(position.quantity for position in _held(order, leg, ctx))
        if held * leg.sign >= 0 or abs(held) < units(order, leg):
            return _fail(name, "A closing leg exceeds or opposes no held position")
        claimed = sum(_open_quantity(item, order, leg) for item in resting)
        if order.purpose == "exit" and abs(held) < units(order, leg) + claimed:
            return _fail(
                name,
                f"Resting orders would close {claimed} of the {abs(held)} held: "
                f"cancel {ids} first",
            )
    if order.purpose == "flatten" and resting:
        return _pass(name, f"Reduces a held position; cancels {ids} first")
    return _pass(name, "Every leg reduces a held position")


def check_instrument(order: Order, ctx: GateContext) -> Check:
    name = "instrument"
    if order.purpose != "entry":
        return _pass(name, "Closing orders need no registration")
    if ctx.strategy is None:
        return _fail(name, "Strategy is not registered")
    needed = {
        "short"
        if leg.asset_class == "stock" and leg.side == "sell"
        else leg.asset_class
        for leg in order.legs
    }
    if not needed <= ctx.strategy.asset_classes:
        return _fail(name, "Asset class is not registered for this strategy")
    if order.underlying not in ctx.strategy.universe:
        return _fail(name, "Symbol is outside this strategy's universe")
    return _pass(name, "Registered asset class and symbol")


Holding = tuple[str, str, OptionContract | None, Decimal]


def _book(ctx: GateContext) -> list[Holding]:
    """Every holding as (underlying, asset class, contract, quantity)."""
    return [
        (p.underlying, p.asset_class, p.option, p.quantity)
        for p in ctx.portfolio.positions
    ]


def _projected(order: Order, ctx: GateContext) -> list[Holding]:
    """The book as it would be after the order fills in full."""
    return _book(ctx) + [
        (order.underlying, leg.asset_class, leg.option, leg.sign * units(order, leg))
        for leg in order.legs
    ]


def _net(
    holdings: list[Holding], underlying: str, right: str
) -> dict[OptionContract, Decimal]:
    net: dict[OptionContract, Decimal] = {}
    for name, _, option, quantity in holdings:
        if name == underlying and option is not None and option.right == right:
            net[option] = net.get(option, Decimal(0)) + quantity
    return net


def _uncovered(holdings: list[Holding], underlying: str, right: str) -> list:
    """The (contract, contracts) of one right with no long option to cap them."""
    return _capped(_net(holdings, underlying, right))[1]


def _call_shortfall(holdings: list[Holding], underlying: str) -> Decimal:
    """Uncapped short calls, in contracts, beyond what held shares cover."""
    short = sum(
        (quantity for _, quantity in _uncovered(holdings, underlying, "call")),
        Decimal(0),
    )
    shares = sum(
        quantity
        for name, asset_class, _, quantity in holdings
        if name == underlying and asset_class == "stock"
    )
    return max(Decimal(0), short - max(Decimal(0), shares) / HUNDRED)


def _bare_above(holdings: list[Holding], underlying: str) -> Decimal:
    """Contracts' worth of a rise that nothing held stops, short stock included."""
    net = Decimal(0)
    for name, kind, option, quantity in holdings:
        if name == underlying and kind == "stock":
            net += quantity / HUNDRED
        elif name == underlying and option is not None and option.right == "call":
            net += quantity
    return max(Decimal(0), -net)


# More resting orders than this on one stock are taken to sell all they can.
RESTING_SETS = 8


def _resting(order: Order, ctx: GateContext) -> list[list[Holding]]:
    """What each resting order would still add to the book. A flatten's rivals go
    before it is sent, so they are left out."""
    gone = {item.broker_order_id for item in rivals(order, ctx)}
    if order.purpose != "flatten":
        gone = set()
    found = []
    for item in ctx.open_orders or ():
        if item.broker_order_id in gone:
            continue
        legs = []
        for key, quantity in item.remaining.items():
            name, option = read_key(key)
            legs.append((name, "option" if option else "stock", option, quantity))
        found.append(legs)
    if len(found) > RESTING_SETS:
        return [[leg for legs in found for leg in legs if leg[3] < 0]]
    return found


def _worst_of(
    measure: Callable[[list[Holding]], Decimal],
    book: list[Holding],
    resting: list[list[Holding]],
) -> Decimal:
    """The most a measure comes to, whichever of the resting orders fill."""
    books = [book]
    for legs in resting:
        books += [found + legs for found in books]
    return max(measure(found) for found in books)


def _bares_a_call(order: Order, before, after, resting) -> str | None:
    """Why an order would leave a loss without a ceiling, or None."""
    name = order.underlying

    def rises(measure: Callable[[list[Holding], str], Decimal]) -> bool:
        now, then = (
            _worst_of(lambda book: measure(book, name), book, resting)
            for book in (before, after)
        )
        return then > now

    now = _call_shortfall(after, name) > _call_shortfall(before, name)
    if now or rises(_call_shortfall):
        text = "Short calls would exceed long calls and held shares"
        return text if now else f"{text}, with the orders that rest here filled"
    short = any(kind == "stock" and n == name and q < 0 for n, kind, _, q in before)
    if order.purpose != "entry" and short and rises(_bare_above):
        return (
            "This bought call caps the loss of the short stock beside it: buy the "
            "shares back first"
        )
    if order.purpose == "entry" and any(
        _call_shortfall(before, held) for held in {item[0] for item in before}
    ):
        return "A call is sold here without cover. Buy it back before anything else"
    return None


def _put_obligation(holdings: list[Holding]) -> Decimal:
    """Cash needed to secure every uncapped short put in the book."""
    return sum(
        (
            contracts * HUNDRED * option.strike
            for name in {holding[0] for holding in holdings}
            for option, contracts in _uncovered(holdings, name, "put")
        ),
        Decimal(0),
    )


def _cash_reason(after: list[Holding]) -> str:
    if _put_obligation(after):
        return "Short puts would exceed long puts and free cash"
    return "The order can cost more than the free cash"


def order_debit(order: Order, ctx: GateContext) -> Decimal | None:
    """Most cash an order can spend, or None when no price bounds it."""
    if len(order.legs) > 1:
        if order.limit_price is None:
            return None
        return max(Decimal(0), order.limit_price) * order.quantity * HUNDRED
    leg = order.legs[0]
    if leg.side == "sell":
        return Decimal(0)
    price = order.limit_price or order.stop_price
    if price is None:
        quote = leg_quote(order, leg, ctx)
        if quote is None:
            return None
        price = quote.price
    return units(order, leg) * leg.multiplier * price


def _wrong_expiry(order: Order, ctx: GateContext) -> str | None:
    """Why the last day of an option entry does not do, or None."""
    expiries = {leg.option.expiry for leg in order.legs if leg.option}
    if order.purpose != "entry" or not expiries:
        return None
    if len(expiries) > 1:
        return "Legs with different expiries have no defined risk here"
    days = (expiries.pop() - trading_date(ctx)).days
    allowed = ctx.strategy is not None and ctx.strategy.allow_short_expiry
    # Alpaca stops new positions during that day and closes others by itself.
    if days <= 0 or (days < ctx.limits.options.min_days_to_expiry and not allowed):
        return f"Expiry is {days} days away"
    return None


def check_options_defined_risk(order: Order, ctx: GateContext) -> Check:
    """Every short option stays capped, on the book as it would be after a fill.

    Runs for exits too: selling the long leg of a spread or the shares under a
    covered call would leave a naked short. An order may leave a shortfall
    only if it makes no shortfall worse. A closing order that does not
    raise what short puts need is never refused for what it costs. Otherwise a short
    put, whose loss has a ceiling, could lock in a short stock, whose loss has none.
    """
    name = "options_defined_risk"
    wrong = _wrong_expiry(order, ctx)
    if wrong is not None:
        return _fail(name, wrong)
    before = _book(ctx)
    after = _projected(order, ctx)
    if ctx.open_orders is None and any(option for _, _, option, _ in before + after):
        return _fail(name, "Open orders are not known, so what covers what is not")
    resting = _resting(order, ctx)
    bare = _bares_a_call(order, before, after, resting)
    if bare is not None:
        return _fail(name, bare)

    owed, owes = (_worst_of(_put_obligation, book, resting) for book in (before, after))
    if order.purpose != "entry" and owes <= owed:
        return _pass(name, "Closes a position and asks no more of short puts")
    debit = order_debit(order, ctx)
    cash = ctx.portfolio.cash
    if debit is None:
        return _fail(name, "No price to measure the cash short puts need")
    if max(Decimal(0), owes - cash + debit) > max(Decimal(0), owed - cash):
        return _fail(name, _cash_reason(after))
    return _pass(name, "Every short option stays covered after the order")


Group = dict[OptionContract, Decimal]


def _option_groups(holdings: list[Holding], underlying: str) -> list[Group]:
    """Held long options and the shorts they cap, by what settles together.

    A short whose cap expires later settles before it, so that pair is a group of
    its own. Shorts that shares or cash cover are left out, as premium_at_risk
    leaves them out: the cover and position checks measure those.
    """
    groups: dict[tuple[date, date], Group] = {}

    def add(expiries: tuple[date, date], option: OptionContract, quantity: Decimal):
        group = groups.setdefault(expiries, {})
        group[option] = group.get(option, Decimal(0)) + quantity

    for right in ("call", "put"):
        net = _net(holdings, underlying, right)
        for option, quantity in net.items():
            if quantity > 0:
                add((option.expiry, option.expiry), option, quantity)
        for short, long, quantity in _capped(net)[0]:
            settles = (short.expiry, long.expiry)
            add(settles, short, -quantity)
            # With one expiry the next two lines cancel out.
            add((long.expiry, long.expiry), long, -quantity)
            add(settles, long, quantity)
    return list(groups.values())


def _group_risk(group: Group, cost: dict[OptionContract, Decimal]) -> Decimal:
    """The most a group can lose at expiry, and never less than its longs cost.

    `cost` is what each contract was bought for, or sold for when it is short. A
    long option that outlives its short is worth at least what exercise brings.
    """
    worst = min(
        sum(quantity * _intrinsic(option, spot) for option, quantity in group.items())
        for spot in [Decimal(0), *(option.strike for option in group)]
    )
    paid = sum(quantity * cost[option] for option, quantity in group.items())
    longs = sum(max(Decimal(0), q) * cost[option] for option, q in group.items())
    return max(longs, paid - worst * HUNDRED)


def held_premium(ctx: GateContext) -> Decimal:
    """Premium at risk in the options already held, spreads at their worst loss."""
    holdings = _book(ctx)
    total = Decimal(0)
    for underlying in {name for name, _, option, _ in holdings if option}:
        spent: dict[OptionContract, tuple[Decimal, Decimal]] = {}
        for p in ctx.portfolio.positions:
            if p.underlying == underlying and p.option is not None:
                basis, held = spent.get(p.option, (Decimal(0), Decimal(0)))
                spent[p.option] = (basis + p.cost_basis, held + p.quantity)
        cost = {option: basis / held for option, (basis, held) in spent.items() if held}
        total += sum(
            _group_risk(group, cost) for group in _option_groups(holdings, underlying)
        )
    return total


def check_options_size(order: Order, ctx: GateContext) -> Check:
    name = "options_size"
    if order.purpose != "entry" or not any(leg.option for leg in order.legs):
        return _pass(name, "No option risk opened")
    at_risk = premium_at_risk(order)
    if at_risk is None:
        return _fail(name, "Premium at risk cannot be bounded")
    options = ctx.limits.options
    return _worst(
        name,
        [
            _cap(name, at_risk, options.max_premium_per_trade_pct, ctx, "Premium"),
            _cap(
                name,
                held_premium(ctx) + at_risk,
                options.max_premium_total_pct,
                ctx,
                "Total premium",
            ),
        ],
    )


def check_option_quotes(order: Order, ctx: GateContext) -> Check:
    """An option is opened only where it can be sold again at a known, near price.

    The middle of a wide quote is a price nobody pays, and what lies between bid and ask
    is the first loss of the position.
    """
    name = "option_quotes"
    if order.purpose != "entry" or not any(leg.option for leg in order.legs):
        return _pass(name, "No option opened")
    limits, widest, indicative = ctx.limits.options, Decimal(0), False
    for leg in order.legs:
        quote = leg_quote(order, leg, ctx)
        if quote is None or quote.bid is None or quote.ask is None:
            return _fail(name, "An option has no bid and ask")
        if not 0 <= quote.bid <= quote.ask or quote.ask == 0:
            return _fail(name, "An option's bid and ask do not make sense")
        middle = (quote.bid + quote.ask) / 2
        widest = max(widest, (quote.ask - quote.bid) / middle * HUNDRED)
        indicative = indicative or quote.indicative
    if indicative and not limits.indicative_quotes:
        return _fail(
            name,
            "These quotes are indicative, not the exchanges' own. The owner allows "
            "that on paper with options.indicative_quotes in the risk limits",
        )
    detail = f"The widest quote is {widest:.1f}% against {limits.max_spread_pct}%"
    if widest > limits.max_spread_pct:
        return _fail(name, detail)
    if indicative:
        detail += ". THE QUOTES ARE INDICATIVE, not the exchanges' own"
        return Check(name=name, status="warn", detail=detail)
    return _pass(name, detail)


def check_stop_move(order: Order, ctx: GateContext) -> Check:
    """A stop moves only where it lowers risk, for the same shares.

    Up under a long, down over a short, and not past the last price, where it would
    trigger at once.
    """
    name = "stop_move"
    if ctx.moves is None:
        return _pass(name, "Moves no stop")
    stop = ctx.moved_stop
    if stop is None or stop.broker_order_id != ctx.moves:
        return _fail(name, "The stop to move does not rest at the broker")
    if order.purpose != "exit" or order.order_type != "stop":
        return _fail(name, "Only a stop takes the place of a stop")
    if stop.part_filled:
        return _fail(name, "The stop is filling. Flatten what is left instead")
    if order_quantities(order) != {stop.instrument: stop.quantity}:
        return _fail(name, "The moved stop must be for the same shares")
    sign = 1 if stop.quantity < 0 else -1
    if (order.stop_price - stop.stop_price) * sign <= 0:
        return _fail(name, "A stop only moves up under a long, or down over a short")
    quote = leg_quote(order, order.legs[0], ctx)
    if quote is None:
        return _fail(name, "No quote to compare the new stop with")
    if (quote.price - order.stop_price) * sign <= 0:
        return _fail(name, "The new stop would trigger at once")
    return _pass(name, f"Moves from {stop.stop_price:f} to {order.stop_price:f}")


def check_shorts(order: Order, ctx: GateContext) -> Check:
    name = "shorts"
    if order.purpose != "entry" or not _is_short_stock(order):
        return _pass(name, "No short opened")
    if route(order, ctx) != "alpaca":
        return _fail(name, "Shorts trade only in the Alpaca margin account")
    borrow = ctx.borrow.get(order.underlying)
    if borrow is None or not (borrow.shortable and borrow.easy_to_borrow):
        return _fail(name, "No locate: not shortable or hard to borrow")
    if order.attached_stop is None:
        return _fail(name, "A short needs an attached stop")
    times = leverage_of(order.underlying, ctx)
    if times is None:
        return _fail(name, "Its leverage is not known")
    # Order validation guarantees a limit price below the attached stop.
    notional = units(order, order.legs[0]) * order.limit_price * times
    short = [
        position
        for position in ctx.portfolio.positions
        if position.asset_class == "stock" and position.quantity < 0
    ]
    in_name = _leveraged([p for p in short if p.underlying == order.underlying], ctx)
    gross = _leveraged(short, ctx)
    if gross is None:
        return _fail(name, "The leverage of a fund held short is not known")
    shorts = ctx.limits.shorts
    return _worst(
        name,
        [
            _cap(name, in_name + notional, shorts.max_per_name_pct, ctx, "Short"),
            _cap(name, gross + notional, shorts.max_gross_pct, ctx, "Gross short"),
        ],
    )


def check_margin(order: Order, ctx: GateContext) -> Check:
    name = "margin"
    if order.purpose != "entry":
        return _pass(name, "Closing orders release margin")
    notional = order_notional(order, ctx)
    equity = ctx.portfolio.equity
    if notional is None or equity <= 0:
        return _fail(name, "No quote for every leg, or equity is not positive")
    margin = ctx.limits.margin
    times = leverage_of(order.underlying, ctx)
    held = _leveraged(ctx.portfolio.positions, ctx)
    if times is None or held is None:
        return _fail(name, "The leverage of a fund is not known")
    ratio = (held + notional * times) / equity
    detail = f"Gross exposure {ratio:.2f}x against {margin.max_gross_exposure_ratio}x"
    if ratio > margin.max_gross_exposure_ratio:
        return _fail(name, detail)
    required = (
        ctx.portfolio.maintenance_requirement
        + notional * min(HUNDRED, margin.assumed_maintenance_rate_pct * times) / HUNDRED
    )
    if required > 0:
        cushion = (equity - required) / required * HUNDRED
        detail += f"; estimated maintenance cushion {cushion:.0f}%"
        if cushion < margin.min_maintenance_cushion_pct:
            return _fail(name, detail)
    if ratio >= margin.max_gross_exposure_ratio * ctx.limits.near_limit_fraction:
        return Check(name=name, status="warn", detail=detail)
    return _pass(name, detail)


def check_crypto(order: Order, ctx: GateContext) -> Check:
    name = "crypto"
    leg = order.legs[0]
    if order.purpose != "entry" or leg.asset_class != "crypto":
        return _pass(name, "No crypto opened")
    if leg.side != "buy" or order.limit_price is None:
        return _fail(name, "Crypto is spot only: limit buys")
    held = sum(
        position.value
        for position in ctx.portfolio.positions
        if position.asset_class == "crypto"
    )
    bought = units(order, leg) * order.limit_price
    return _cap(name, held + bought, ctx.limits.crypto_max_pct, ctx, "Crypto")


def _waits_for_better(order: Order, reference: Decimal) -> bool:
    """An exit that rests, and can only fill at a better price than the last one."""
    if order.purpose != "exit" or len(order.legs) != 1:
        return False
    return (order.limit_price - reference) * -order.legs[0].sign > 0


def check_order_type(order: Order, ctx: GateContext) -> Check:
    name = "order_type"
    if order.order_type == "market" and order.purpose != "flatten":
        return _fail(name, "Market orders only flatten on the kill switch")
    if order.order_type != "limit":
        if order.purpose == "entry":
            return _fail(name, "Entries are limit orders")
        return _pass(name, "Stop or flatten order closing a position")
    reference = Decimal(0)
    for leg in order.legs:
        quote = leg_quote(order, leg, ctx)
        if quote is None:
            return _fail(name, "No quote to compare the limit with")
        reference += (leg.sign if len(order.legs) > 1 else 1) * leg.ratio * quote.price
    if reference == 0:
        return _fail(name, "Net reference price is zero")
    if _waits_for_better(order, reference):
        return _pass(name, "A target that waits for a better price")
    distance = abs(order.limit_price - reference) / abs(reference) * HUNDRED
    limit = ctx.limits.order.max_limit_distance_pct
    detail = f"Limit is {distance:.2f}% from the last price against {limit}%"
    return _fail(name, detail) if distance > limit else _pass(name, detail)


def _covers_short_stock(order: Order) -> bool:
    leg = order.legs[0]
    return order.purpose != "entry" and leg.asset_class == "stock" and leg.side == "buy"


def _always_closes(order: Order, ctx: GateContext) -> bool:
    """Whether a close may end over the cap, because what it leaves is bounded.

    Buying back options that were sold: whatever the price does, that changes the result
    by what they pay out, which is never below zero, less what is paid now. So the most
    the book can lose grows by no more than the debit.

    Selling held stock: the risk may rise. But no sold call is left bare, which
    `check_options_defined_risk` sees to, and a bought option loses no more than it is
    worth. And a book that nobody can close is worse: stock and a bought put can each
    hold the other in.

    Flattening bought options, when only bought options are left: those lose no more
    than they are worth. Among many of them no single step may lower the exposure.
    """
    if order.purpose == "entry":
        return False
    only_bought = all(
        option and quantity > 0 for _, _, option, quantity in _left_over(order, ctx)
    )
    if order.purpose == "flatten" and only_bought:
        return True
    return order.legs[0].asset_class == "stock" or all(
        leg.side == "buy" for leg in order.legs
    )


def _most_left(left: list[Holding], ctx: GateContext) -> str:
    """The most the rest of a book in one underlying can lose from here, in words."""
    if not left:
        return "nothing"
    if any(kind == "stock" and quantity < 0 for _, kind, _, quantity in left):
        return "NO LIMIT: short stock is left"
    if _call_shortfall(left, left[0][0]):
        return "NO LIMIT: a sold call is left without cover"
    total = _put_obligation(left) + sum(
        _intrinsic(short, long.strike) * contracts * HUNDRED
        for right in ("call", "put")
        for short, long, contracts in _capped(_net(left, left[0][0], right))[0]
    )
    for name, _, option, quantity in left:
        if quantity > 0:
            quote = ctx.quotes.get(instrument_key(name, option))
            if quote is None:
                return f"NOT MEASURED: no quote for {instrument_key(name, option)}"
            total += quantity * (HUNDRED if option else 1) * quote.price
    return f"{total.normalize():f}"


def _left_over(order: Order, ctx: GateContext) -> list[Holding]:
    """What an order leaves of a book in its underlying."""
    sums: dict[tuple, Decimal] = {}
    for name, kind, option, quantity in _projected(order, ctx):
        if name == order.underlying:
            place = (name, kind, option)
            sums[place] = sums.get(place, Decimal(0)) + quantity
    return [(*place, quantity) for place, quantity in sums.items() if quantity]


# Names shown of a longer list. The person's text has room for no more.
NAMES_SHOWN = 4


def _names(holdings: Iterable[Holding]) -> str:
    names = sorted(instrument_key(name, option) for name, _, option, _ in holdings)
    more = len(names) - NAMES_SHOWN
    text = ", ".join(names[:NAMES_SHOWN])
    return f"{text} and {more} more" if more > 0 else text


def _over_the_cap(
    order: Order, after: Decimal, found: Check, ctx: GateContext
) -> Check:
    """A close that goes on although it ends over the cap, and what it leaves."""
    left = _left_over(order, ctx)
    # A sold call stands on what is left, so it goes before that.
    sold = [h for h in left if h[2] and h[2].right == "call" and h[3] < 0]
    same_side = [
        (name, kind, option, quantity)
        for name, kind, option, quantity in left
        if quantity * (-1 if option and option.right == "put" else 1) * after > 0
    ]
    detail = (
        f"{found.detail}. It closes a position, so it goes on. Left: {_names(left)}. "
        f"The most that can lose now: {_most_left(left, ctx)}. "
        f"Close next: {_names(sold or same_side)}"
    )
    return Check(name=found.name, status="warn", detail=detail)


def _close_first(order: Order, after: Decimal, parts: dict[str, Decimal]) -> str:
    """What to close before a hedge, so that the rest does not stand bare."""
    if order.purpose == "entry":
        return ""
    same_side = sorted(key for key, value in parts.items() if value * after > 0)
    return f". This would close a hedge: first close some of {', '.join(same_side)}"


def check_position_size(order: Order, ctx: GateContext) -> Check:
    """Exposure to one underlying, also when a close would lay it bare.

    Buying back short stock always passes: its loss has no ceiling. So does a flatten
    nobody can measure, as in a halted stock: it is the way out.
    """
    name = "position_size"
    if _covers_short_stock(order):
        return _pass(name, "Buys back short stock, whose loss has no ceiling")
    underlying = ctx.quotes.get(order.underlying)
    added = order_exposure(order, ctx)
    if underlying is None or added is None:
        missing = "No underlying quote or option delta"
        if order.purpose == "flatten":
            detail = f"NOT MEASURED: {missing}. A flatten does not wait"
            return Check(name=name, status="warn", detail=detail)
        return _fail(name, missing)
    parts = {
        position.key: _position_exposure(position, underlying.price)
        for position in ctx.portfolio.positions
        if position.underlying == order.underlying
    }
    current = sum(parts.values(), Decimal(0))
    after = current + added
    if abs(after) <= abs(current):
        return _pass(name, "Reduces exposure to this underlying")
    # A closing order never waits for a name to be looked up.
    times = leverage_of(order.underlying, ctx) if order.purpose == "entry" else 1
    if times is None:
        return _fail(name, "Its leverage is not known")
    limit = ctx.limits.position_max_per_underlying_pct
    label = "Delta-adjusted exposure"
    if times > 1:
        label += f", counted {times:f} times for the fund's leverage,"
    found = _cap(name, abs(after) * times, limit, ctx, label)
    if found.status != "fail":
        return found
    unread = order.purpose == "exit" and ctx.limits.unattended_paper_orders
    if unread and order.legs[0].asset_class == "stock":
        # Nobody reads the warning, so nobody closes what is left.
        detail = f"{found.detail}. No person is asked, so only a flatten may do this"
        return _fail(name, detail)
    if _always_closes(order, ctx):
        return _over_the_cap(order, after, found, ctx)
    return _fail(name, found.detail + _close_first(order, after, parts))


def _decline(
    name: str, order: Order, level: Decimal, base: Decimal, limit_pct: Decimal
) -> Check:
    if order.purpose != "entry":
        return _pass(name, "Closing orders are allowed in a loss")
    if base <= 0:
        return _fail(name, "No reference equity")
    change = (level - base) / base * HUNDRED
    detail = f"Equity is {change:.2f}% against a limit of -{limit_pct}%"
    return _fail(name, detail) if change <= -limit_pct else _pass(name, detail)


def check_daily_loss(order: Order, ctx: GateContext) -> Check:
    book = ctx.portfolio
    limit = ctx.limits.loss.max_daily_loss_pct
    return _decline("daily_loss", order, book.equity, book.day_start_equity, limit)


def check_drawdown(order: Order, ctx: GateContext) -> Check:
    book = ctx.portfolio
    limit = ctx.limits.loss.max_drawdown_pct
    return _decline("drawdown", order, book.equity, book.peak_equity, limit)


def check_cooldown(order: Order, ctx: GateContext) -> Check:
    """No new entry in an underlying for a while after any exit in it.

    A partial exit counts. The wait is over exactly at its end time.
    """
    name = "cooldown"
    if order.purpose != "entry":
        return _pass(name, "Closing orders never wait")
    if ctx.last_exits is None:
        return _fail(name, "The ledger's exits cannot be read")
    last = ctx.last_exits.get(order.underlying)
    if last is None:
        return _pass(name, f"No exit in {order.underlying} on record")
    until = last + timedelta(minutes=ctx.limits.cooldown.minutes_after_exit)
    if ctx.now < until:
        return _fail(name, f"Exited {order.underlying}: no new entry before {until}")
    return _pass(name, f"The wait after the last exit ended at {until}")


def _lock_end(times: list[datetime], guard: StoplossGuardLimits) -> datetime | None:
    """When the latest lock ends, from stop-out times in order. None without one.

    A stop-out sets a lock when it is the Nth within the lookback, and the lock
    lasts from that stop-out. So a lock outlives the window its stop-outs are
    counted in, and each further stop-out in a run extends it.
    """
    lookback = timedelta(minutes=guard.lookback_minutes)
    locking = [
        last
        for first, last in zip(times, times[guard.stop_outs - 1 :], strict=False)
        if last - first < lookback
    ]
    if not locking:
        return None
    return locking[-1] + timedelta(minutes=guard.lock_minutes)


def _losing_stops(
    order: Order, stops: Iterable[StopOut], guard: StoplossGuardLimits
) -> list[datetime]:
    """Times of the stop-outs that count: losses, and results nobody knows."""
    return sorted(
        stop.at
        for stop in stops
        if (stop.realised is None or stop.realised < 0)
        and (not guard.only_per_symbol or stop.underlying == order.underlying)
    )


def check_stoploss_guard(order: Order, ctx: GateContext) -> Check:
    """No new entry for a while after a run of losing stop-outs.

    Warns when one more losing stop-out would set the lock.
    """
    name = "stoploss_guard"
    if order.purpose != "entry":
        return _pass(name, "Closing orders are never locked")
    if ctx.stop_outs is None:
        return _fail(name, "The ledger's stop-outs cannot be read")
    guard = ctx.limits.stoploss_guard
    times = _losing_stops(order, ctx.stop_outs, guard)
    lookback = timedelta(minutes=guard.lookback_minutes)
    recent = sum(ctx.now - at < lookback for at in times)
    scope = order.underlying if guard.only_per_symbol else "the account"
    detail = (
        f"{recent} losing stop-outs in {scope} within {lookback} "
        f"against {guard.stop_outs}"
    )
    until = _lock_end(times, guard)
    if until is not None and ctx.now < until:
        return _fail(name, f"{detail}: no new entry before {until}")
    if recent and recent + 1 >= guard.stop_outs:
        return Check(name=name, status="warn", detail=detail + ". One more locks.")
    return _pass(name, detail)


def check_order_budget(order: Order, ctx: GateContext) -> Check:
    name = "order_budget"
    if order.purpose != "entry":
        return _pass(name, "Closing orders are outside the budget")
    if order.source == "llm":
        budget = ctx.limits.order.llm_orders_per_day
    else:
        budget = ctx.strategy.runner_orders_per_day if ctx.strategy else 0
    detail = f"{ctx.orders_today} of {budget} orders used today"
    return _fail(name, detail) if ctx.orders_today >= budget else _pass(name, detail)


def check_day_trades(order: Order, ctx: GateContext) -> Check:
    name = "day_trades"
    if order.purpose == "flatten":
        return _pass(name, "Flattening is never blocked")
    if ctx.moves is not None:
        return _pass(name, "Moving a stop trades nothing")
    broker = route(order, ctx)
    limits = ctx.limits.day_trades
    if broker is None or broker in limits.exempt_brokers:
        return _pass(name, "No broker applies the old day-trade count")
    used = ctx.day_trades_5d.get(broker, 0)
    detail = f"{used} of {limits.max_per_5_days} day trades used in 5 days"
    if used < limits.max_per_5_days:
        return _pass(name, detail)
    if order.purpose == "entry":
        return Check(
            name=name, status="warn", detail=detail + ". A same-day exit is refused."
        )
    today = trading_date(ctx)
    opened_today = any(
        position.opened_on == today
        for leg in order.legs
        for position in _held(order, leg, ctx)
    )
    return _fail(name, detail) if opened_today else _pass(name, detail)


def _since_the_close(quote: Quote, ctx: GateContext) -> float:
    """How old a closing price may be while its market stays closed, else 0.

    For an order that waits for the next open there is no newer price than the last
    close. No holiday keeps the market shut for longer than the cap.
    """
    if ctx.closed_since is None or quote.as_of < ctx.closed_since:
        return 0
    shut = (ctx.now - ctx.closed_since).total_seconds()
    return shut if shut <= LONGEST_CLOSURE_SECONDS else 0


def check_freshness(order: Order, ctx: GateContext) -> Check:
    name = "data_freshness"
    if order.purpose == "flatten":
        return _pass(name, "Flattening does not wait for data")
    fresh = ctx.limits.freshness
    limit = fresh.llm_quote_seconds
    if order.source == "runner":
        limit = fresh.runner_quote_seconds
    keys = {order.underlying} | {
        instrument_key(order.underlying, leg.option) for leg in order.legs
    }
    for key in sorted(keys):
        quote = ctx.quotes.get(key)
        if quote is None:
            return _fail(name, f"No quote for {key}")
        age = (ctx.now - quote.as_of).total_seconds()
        if not -CLOCK_SKEW_SECONDS <= age <= max(limit, _since_the_close(quote, ctx)):
            return _fail(name, f"Quote for {key} is {age:.0f} s old against {limit} s")
    if order.purpose == "entry":
        if ctx.regime is None:
            return _fail(name, "No regime reading")
        age = (ctx.now - ctx.regime.as_of).total_seconds()
        if not -CLOCK_SKEW_SECONDS <= age <= fresh.regime_seconds:
            return _fail(name, f"Regime reading is {age:.0f} s old")
    return _pass(name, "Quotes and regime are fresh")


def check_wash_sale(order: Order, ctx: GateContext) -> Check:
    name = "wash_sale"
    acquires = any(
        leg.side == ("sell" if leg.option and leg.option.right == "put" else "buy")
        for leg in order.legs
    )
    if order.purpose != "entry" or not acquires:
        return _pass(name, "Acquires nothing")
    today = trading_date(ctx)
    window = ctx.limits.wash_sale.window_days
    recent = [
        sale
        for sale in ctx.loss_sales
        if sale.underlying == order.underlying
        and 0 <= (today - sale.sold_on).days <= window
    ]
    if not recent:
        return _pass(name, f"No loss sale in the last {window} days in read accounts")
    detail = f"Loss sale on {recent[0].sold_on}: buying now would be a wash sale"
    status = "warn" if ctx.limits.wash_sale.advisory else "fail"
    return Check(name=name, status=status, detail=detail)


def check_regime(order: Order, ctx: GateContext) -> Check:
    name = "regime"
    if order.purpose != "entry":
        return _pass(name, "Closing orders are allowed in any regime")
    added = order_exposure(order, ctx)
    if added is None:
        return _fail(name, "No underlying quote or option delta")
    if added <= 0:
        return _pass(name, "Adds no long risk")
    if ctx.regime is None:
        return _fail(name, "No regime reading")
    stress_ok = ctx.strategy is not None and ctx.strategy.registered_for_stress
    if ctx.regime.state == "stressed" and not stress_ok:
        return _fail(name, "Stressed regime: no new long risk for this strategy")
    return _pass(name, f"Regime is {ctx.regime.state}")


CHECKS: tuple[Callable[[Order, GateContext], Check], ...] = (
    check_kill_switch,
    check_reconciliation,
    check_account,
    check_closes_position,
    check_instrument,
    check_leverage,
    check_options_defined_risk,
    check_options_size,
    check_option_quotes,
    check_stop_move,
    check_shorts,
    check_margin,
    check_crypto,
    check_order_type,
    check_position_size,
    check_daily_loss,
    check_drawdown,
    check_cooldown,
    check_stoploss_guard,
    check_order_budget,
    check_day_trades,
    check_freshness,
    check_wash_sale,
    check_regime,
)


def run_gate(order: Order, ctx: GateContext) -> tuple[Check, ...]:
    return tuple(check(order, ctx) for check in CHECKS)


def passed(checks: tuple[Check, ...]) -> bool:
    return all(check.status != "fail" for check in checks)
