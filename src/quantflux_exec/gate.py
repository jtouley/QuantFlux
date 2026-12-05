"""The risk gate: pure functions, one per check, over an order and a context.

Nothing here reads a clock, a file or a broker. The server builds the context,
and the same order with the same context always gets the same verdicts. Checks
fail closed: a missing quote, delta, regime or strategy is a failure.
"""

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime

from quantflux_exec.models import (
    Borrow,
    BrokerName,
    Frozen,
    Leg,
    LossSale,
    OptionContract,
    Order,
    Portfolio,
    Position,
    Quote,
    Regime,
    RiskLimits,
    Strategy,
    instrument_key,
)

EXCHANGE_TIME = ZoneInfo("America/New_York")
CLOCK_SKEW_SECONDS = 5
HUNDRED = Decimal(100)


class Check(Frozen):
    name: str
    status: Literal["pass", "warn", "fail"]
    detail: str


class GateContext(Frozen):
    now: AwareDatetime
    limits: RiskLimits
    strategy: Strategy | None
    portfolio: Portfolio
    quotes: dict[str, Quote]
    borrow: dict[str, Borrow]
    regime: Regime | None
    orders_today: int
    day_trades_5d: dict[BrokerName, int]
    loss_sales: tuple[LossSale, ...]
    kill_switch: bool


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


def premium_at_risk(order: Order) -> Decimal | None:
    """The most an option entry can lose at expiry, from its own legs.

    Zero for orders that buy no option: covered calls and cash-secured puts
    risk stock or cash, which the cover and position checks measure. None when
    there is no limit price or the legs leave the loss unbounded.
    """
    longs = [leg for leg in order.legs if leg.option and leg.side == "buy"]
    if not longs:
        return Decimal(0)
    if order.limit_price is None:
        return None
    legs = [leg for leg in order.legs if leg.option]
    calls = sum(leg.sign * leg.ratio for leg in legs if leg.option.right == "call")
    if calls < 0:
        return None
    worst = min(
        sum(leg.sign * leg.ratio * _intrinsic(leg, spot) for leg in legs)
        for spot in [Decimal(0), *(leg.option.strike for leg in legs)]
    )
    loss = order.limit_price - worst
    return max(Decimal(0), loss) * HUNDRED * order.quantity


def _intrinsic(leg: Leg, spot: Decimal) -> Decimal:
    strike = leg.option.strike
    gain = spot - strike if leg.option.right == "call" else strike - spot
    return max(Decimal(0), gain)


def max_loss(order: Order) -> Decimal | None:
    """Worst-case loss of an entry, or None when it is not defined by the order."""
    if order.purpose != "entry" or _is_short_stock(order):
        return None
    if any(leg.option for leg in order.legs):
        return premium_at_risk(order)
    if order.limit_price is None:
        return None
    return order.quantity * order.legs[0].ratio * order.limit_price


def check_kill_switch(order: Order, ctx: GateContext) -> Check:
    name = "kill_switch"
    if ctx.kill_switch and order.purpose == "entry":
        return _fail(name, "The kill switch is on. The owner must clear it.")
    return _pass(name, "Kill switch is off or the order reduces risk")


def check_account(order: Order, ctx: GateContext) -> Check:
    name = "account"
    broker = route(order, ctx)
    if broker is None:
        return _fail(name, "No configured broker account fits this order")
    if ctx.limits.accounts[broker] != order.account_alias:
        return _fail(name, f"Orders routed to {broker} must use its QuantFlux account")
    return _pass(name, f"Routes to {broker} as {order.account_alias}")


def check_closes_position(order: Order, ctx: GateContext) -> Check:
    """An exit or flatten may only shrink a position that exists."""
    name = "closes_position"
    if order.purpose == "entry":
        return _pass(name, "Not a closing order")
    for leg in order.legs:
        held = sum(position.quantity for position in _held(order, leg, ctx))
        if held * leg.sign >= 0 or abs(held) < units(order, leg):
            return _fail(name, "A closing leg exceeds or opposes no held position")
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


def _uncovered(holdings: list[Holding], underlying: str, right: str) -> list:
    """Short options of one right left without a long option to cap them.

    A long option caps a short one when it expires no earlier. Returns the
    uncovered (contract, contracts) pairs.
    """
    net: dict[OptionContract, Decimal] = {}
    for name, _, option, quantity in holdings:
        if name == underlying and option is not None and option.right == right:
            net[option] = net.get(option, Decimal(0)) + quantity
    longs = sorted(
        ([option, quantity] for option, quantity in net.items() if quantity > 0),
        key=lambda item: item[0].expiry,
    )
    shorts = sorted(
        ((option, -quantity) for option, quantity in net.items() if quantity < 0),
        key=lambda item: item[0].expiry,
        reverse=True,
    )
    left = []
    for option, short in shorts:
        for long in longs:
            if long[0].expiry >= option.expiry and long[1] > 0:
                used = min(long[1], short)
                long[1] -= used
                short -= used
        if short > 0:
            left.append((option, short))
    return left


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


def check_options_defined_risk(order: Order, ctx: GateContext) -> Check:
    """Every short option stays capped, on the book as it would be after a fill.

    Runs for exits too: selling the long leg of a spread or the shares under a
    covered call would leave a naked short. An order may leave a shortfall
    only if it makes no shortfall worse.
    """
    name = "options_defined_risk"
    legs = [leg for leg in order.legs if leg.option]
    if order.purpose == "entry" and legs:
        expiries = {leg.option.expiry for leg in legs}
        if len(expiries) > 1:
            return _fail(name, "Legs with different expiries have no defined risk here")
        days = (expiries.pop() - trading_date(ctx)).days
        allowed = ctx.strategy is not None and ctx.strategy.allow_short_expiry
        if days < 0 or (days < ctx.limits.options.min_days_to_expiry and not allowed):
            return _fail(name, f"Expiry is {days} days away")

    before = _book(ctx)
    after = _projected(order, ctx)
    if _call_shortfall(after, order.underlying) > _call_shortfall(
        before, order.underlying
    ):
        return _fail(name, "Short calls would exceed long calls and held shares")

    def put_shortfall(holdings: list[Holding], cash: Decimal) -> Decimal:
        return max(Decimal(0), _put_obligation(holdings) - cash)

    debit = order_debit(order, ctx)
    cash = ctx.portfolio.cash
    if debit is None:
        if _put_obligation(after) > _put_obligation(before):
            return _fail(name, "No price to measure the cash short puts need")
        debit = Decimal(0)
    if put_shortfall(after, cash - debit) > put_shortfall(before, cash):
        return _fail(name, "Short puts would exceed long puts and free cash")
    return _pass(name, "Every short option stays covered after the order")


def check_options_size(order: Order, ctx: GateContext) -> Check:
    name = "options_size"
    if order.purpose != "entry" or not any(leg.option for leg in order.legs):
        return _pass(name, "No option risk opened")
    at_risk = premium_at_risk(order)
    if at_risk is None:
        return _fail(name, "Premium at risk cannot be bounded")
    held = sum(
        position.cost_basis
        for position in ctx.portfolio.positions
        if position.option is not None and position.quantity > 0
    )
    options = ctx.limits.options
    return _worst(
        name,
        [
            _cap(name, at_risk, options.max_premium_per_trade_pct, ctx, "Premium"),
            _cap(
                name,
                held + at_risk,
                options.max_premium_total_pct,
                ctx,
                "Total premium",
            ),
        ],
    )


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
    # Order validation guarantees a limit price below the attached stop.
    notional = units(order, order.legs[0]) * order.limit_price
    short = [
        position
        for position in ctx.portfolio.positions
        if position.asset_class == "stock" and position.quantity < 0
    ]
    in_name = sum(-p.value for p in short if p.underlying == order.underlying)
    gross = sum(-p.value for p in short)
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
    gross = sum(abs(position.value) for position in ctx.portfolio.positions) + notional
    ratio = gross / equity
    detail = f"Gross exposure {ratio:.2f}x against {margin.max_gross_exposure_ratio}x"
    if ratio > margin.max_gross_exposure_ratio:
        return _fail(name, detail)
    required = (
        ctx.portfolio.maintenance_requirement
        + notional * margin.assumed_maintenance_rate_pct / HUNDRED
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
    distance = abs(order.limit_price - reference) / abs(reference) * HUNDRED
    limit = ctx.limits.order.max_limit_distance_pct
    detail = f"Limit is {distance:.2f}% from the last price against {limit}%"
    return _fail(name, detail) if distance > limit else _pass(name, detail)


def check_position_size(order: Order, ctx: GateContext) -> Check:
    name = "position_size"
    underlying = ctx.quotes.get(order.underlying)
    added = order_exposure(order, ctx)
    if underlying is None or added is None:
        return _fail(name, "No underlying quote or option delta")
    current = sum(
        _position_exposure(position, underlying.price)
        for position in ctx.portfolio.positions
        if position.underlying == order.underlying
    )
    after = current + added
    if abs(after) <= abs(current):
        return _pass(name, "Reduces exposure to this underlying")
    limit = ctx.limits.position_max_per_underlying_pct
    return _cap(name, abs(after), limit, ctx, "Delta-adjusted exposure")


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
        if not -CLOCK_SKEW_SECONDS <= age <= limit:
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
    check_account,
    check_closes_position,
    check_instrument,
    check_options_defined_risk,
    check_options_size,
    check_shorts,
    check_margin,
    check_crypto,
    check_order_type,
    check_position_size,
    check_daily_loss,
    check_drawdown,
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
