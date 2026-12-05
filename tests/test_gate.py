"""Each gate check, on both sides of its limit. Synthetic inputs only."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from exec_fixtures import (
    EXPIRY,
    LIMITS,
    LIVE,
    NOW,
    QUOTES,
    STRATEGY,
    TODAY,
    context,
    contract,
    key,
    leg,
    order,
    position,
    quote,
)
from pydantic import ValidationError

from quantflux_exec import gate
from quantflux_exec.models import Borrow, LossSale, Regime

CALL, FAR_CALL = contract(100), contract(110)
PUT, FAR_PUT = contract(100, "put"), contract(90, "put")
LONG_CALL = order(leg(option=CALL), quantity=2, limit_price=5)
DEBIT_SPREAD = order(
    leg(option=CALL), leg("sell", option=FAR_CALL), quantity=2, limit_price=3
)
CREDIT_SPREAD = order(
    leg("sell", option=PUT), leg(option=FAR_PUT), quantity=2, limit_price=-3
)
SHORT = order(leg("sell"), quantity=40, limit_price=100, attached_stop=105)
BORROW = {"ACME": Borrow(shortable=True, easy_to_borrow=True)}
EXIT = order(leg("sell"), purpose="exit")
HELD = position(10)


def status(check, an_order, ctx) -> str:
    result = check(an_order, ctx)
    assert result.detail
    return result.status


def test_a_plain_entry_passes_every_check() -> None:
    checks = gate.run_gate(order(), context())
    assert [check.name for check in checks if check.status != "pass"] == []
    assert gate.passed(checks)
    assert len({check.name for check in checks}) == len(gate.CHECKS) == 18


def test_one_failure_fails_the_gate() -> None:
    checks = gate.run_gate(order(), context(kill_switch=True))
    assert [check.name for check in checks if check.status == "fail"] == ["kill_switch"]
    assert not gate.passed(checks)


@pytest.mark.parametrize(
    ("fields", "legs"),
    [
        ({"limit_price": None}, ()),
        ({"stop_price": 90}, ()),
        ({"limit_price": -1}, ()),
        ({"purpose": "exit"}, (leg("sell", effect="open"),)),
        ({}, (leg(option=CALL), leg("sell"))),
        ({}, (leg(option=CALL), leg(option=CALL))),
        ({"order_type": "market"}, ()),
    ],
)
def test_incoherent_orders_are_rejected_before_the_gate(fields, legs) -> None:
    with pytest.raises(ValidationError):
        base = order(*legs).model_dump()
        if fields.get("purpose") == "exit":
            base["legs"] = [legs[0].model_dump()]
        type(order()).model_validate(base | fields)


@pytest.mark.parametrize(
    "fields",
    [
        {"attached_stop": 99},
        {"attached_stop": 105, "legs": (leg(),)},
        {"attached_stop": 105, "purpose": "exit"},
        {"attached_stop": 105, "order_type": "stop", "stop_price": 1},
    ],
)
def test_attached_stops_sit_on_the_protective_side(fields) -> None:
    base = SHORT.model_dump() | fields
    if base["purpose"] == "exit":
        base["legs"] = [leg("buy", effect="close").model_dump()]
    if base["order_type"] == "stop":
        base["limit_price"] = None
    with pytest.raises(ValidationError):
        type(SHORT).model_validate(base)
    two_legs = DEBIT_SPREAD.model_dump() | {"attached_stop": 1}
    with pytest.raises(ValidationError):
        type(SHORT).model_validate(two_legs)


def test_option_legs_carry_a_contract() -> None:
    with pytest.raises(ValidationError):
        leg(asset_class="option")


def test_kill_switch_blocks_entries_only() -> None:
    on = context(HELD, kill_switch=True)
    assert status(gate.check_kill_switch, order(), on) == "fail"
    assert status(gate.check_kill_switch, EXIT, on) == "pass"


def test_routing_follows_the_instrument() -> None:
    live = context(limits=LIVE)
    assert gate.route(order(), context()) == "alpaca"
    assert gate.route(order(), live) == "robinhood"
    assert gate.route(LONG_CALL, live) == "robinhood"
    assert gate.route(DEBIT_SPREAD, live) == "alpaca"
    assert gate.route(SHORT, live) == "alpaca"
    held_at_robinhood = context(position(10, broker="robinhood"), limits=LIVE)
    assert gate.route(EXIT, held_at_robinhood) == "robinhood"
    assert gate.route(EXIT, context()) is None
    only_alpaca = LIVE.model_copy(update={"accounts": LIMITS.accounts})
    assert gate.route(order(), context(limits=only_alpaca)) is None


def test_account_must_be_the_routed_alias() -> None:
    assert status(gate.check_account, order(), context()) == "pass"
    other = order(account_alias="another-account")
    assert status(gate.check_account, other, context()) == "fail"
    assert status(gate.check_account, EXIT, context()) == "fail"


def test_closing_orders_must_shrink_a_held_position() -> None:
    check = gate.check_closes_position
    assert status(check, order(), context()) == "pass"
    assert status(check, EXIT, context(HELD)) == "pass"
    assert status(check, EXIT, context()) == "fail"
    assert status(check, EXIT, context(position(5))) == "fail"
    assert status(check, EXIT, context(position(-10))) == "fail"
    cover = order(leg("buy"), purpose="exit")
    assert status(check, cover, context(position(-10))) == "pass"


def test_instrument_must_be_registered() -> None:
    check = gate.check_instrument
    assert status(check, order(), context()) == "pass"
    assert status(check, EXIT, context(strategy=None)) == "pass"
    assert status(check, order(), context(strategy=None)) == "fail"
    assert status(check, order(underlying="OTHER"), context()) == "fail"
    long_only = STRATEGY.model_copy(update={"asset_classes": frozenset({"stock"})})
    assert status(check, SHORT, context(strategy=long_only)) == "fail"
    assert status(check, LONG_CALL, context(strategy=long_only)) == "fail"


def test_options_need_defined_risk() -> None:
    check = gate.check_options_defined_risk
    assert status(check, order(), context()) == "pass"
    assert status(check, LONG_CALL, context()) == "pass"
    assert status(check, DEBIT_SPREAD, context()) == "pass"
    assert status(check, CREDIT_SPREAD, context()) == "pass"
    calendar = order(
        leg(option=CALL),
        leg("sell", option=contract(110, expiry=date(2026, 5, 15))),
        limit_price=1,
    )
    assert status(check, calendar, context()) == "fail"


def test_short_expiries_need_the_strategy_to_allow_them() -> None:
    check = gate.check_options_defined_risk
    soon = order(leg(option=contract(100, expiry=TODAY + timedelta(days=3))))
    assert status(check, soon, context()) == "fail"
    assert status(check, soon, context(strategy=None)) == "fail"
    allowed = STRATEGY.model_copy(update={"allow_short_expiry": True})
    assert status(check, soon, context(strategy=allowed)) == "pass"
    expired = order(leg(option=contract(100, expiry=TODAY - timedelta(days=1))))
    assert status(check, expired, context(strategy=allowed)) == "fail"


def test_short_calls_need_shares_and_short_puts_need_cash() -> None:
    check = gate.check_options_defined_risk
    covered_call = order(leg("sell", option=FAR_CALL), quantity=2, limit_price=2)
    assert status(check, covered_call, context()) == "fail"
    assert status(check, covered_call, context(position(200))) == "pass"
    already_written = (position(200), position(-1, FAR_CALL, price="2"))
    assert status(check, covered_call, context(*already_written)) == "fail"
    other_stock = position(200, underlying="OTHER")
    assert status(check, covered_call, context(other_stock)) == "fail"

    secured_put = order(leg("sell", option=PUT), quantity=2, limit_price=4)
    assert status(check, secured_put, context()) == "pass"
    assert status(check, secured_put, context(cash=19_999)) == "fail"
    reserved = (position(-9, PUT, price="4"), position(1, CALL, price="5"))
    assert status(check, secured_put, context(*reserved)) == "fail"


def test_closing_a_hedge_cannot_leave_a_naked_short() -> None:
    check = gate.check_options_defined_risk
    spread = (position(2, CALL, price="5"), position(-2, FAR_CALL, price="2"))
    sell_hedge = order(leg("sell", option=CALL), purpose="exit", quantity=2)
    assert status(check, sell_hedge, context(*spread)) == "fail"
    assert not gate.passed(
        gate.run_gate(sell_hedge, context(*spread, kill_switch=True))
    )
    buy_back = order(leg(option=FAR_CALL), purpose="exit", quantity=2, limit_price=2)
    assert status(check, buy_back, context(*spread)) == "pass"
    close_both = order(
        leg("sell", option=CALL),
        leg(option=FAR_CALL),
        purpose="exit",
        quantity=2,
        limit_price=-3,
    )
    assert status(check, close_both, context(*spread)) == "pass"

    covered = (position(200), position(-2, FAR_CALL, price="2"))
    sell_shares = order(leg("sell"), purpose="exit", quantity=150)
    assert status(check, sell_shares, context(*covered)) == "fail"
    assert (
        status(
            check,
            sell_shares.model_copy(update={"quantity": 1}),
            context(position(201), position(-2, FAR_CALL, price="2")),
        )
        == "pass"
    )

    later = contract(110, expiry=date(2026, 5, 15))
    earlier = contract(100, expiry=date(2026, 3, 20))
    calendar = (position(1, earlier), position(-1, later))
    sell_rest = order(leg("sell"), purpose="exit")
    # The long call expires first, so only the shares cap the later short.
    assert status(check, sell_rest, context(*calendar, position(10))) == "fail"
    shares_cap = (position(1, later), position(-1, earlier), position(10))
    assert status(check, sell_rest, context(*shares_cap)) == "pass"

    naked = (position(-3, FAR_CALL, price="2"),)
    partial = order(leg(option=FAR_CALL), purpose="exit", limit_price=2)
    assert status(
        check, partial.model_copy(update={"quantity": 1}), context(*naked)
    ) == ("pass")


def test_closing_a_long_put_needs_cash_for_the_short_put() -> None:
    check = gate.check_options_defined_risk
    spread = (position(-2, PUT, price="4"), position(2, FAR_PUT, price="1"))
    sell_hedge = order(leg("sell", option=FAR_PUT), purpose="exit", quantity=2)
    assert status(check, sell_hedge, context(*spread)) == "pass"
    assert status(check, sell_hedge, context(*spread, cash=19_999)) == "fail"
    buy_stock = order(quantity=1)
    assert status(check, buy_stock, context(position(-2, PUT), cash=20_000)) == "fail"
    assert status(check, buy_stock, context(position(-2, PUT), cash=20_100)) == "pass"
    spread_stop = order(
        leg("sell", option=PUT),
        leg("sell", option=FAR_PUT),
        order_type="stop",
        stop_price=1,
    )
    assert status(check, spread_stop, context()) == "fail"
    market = order(leg(), purpose="flatten", order_type="market")
    no_quote = context(position(-10), quotes={})
    assert status(check, market, no_quote) == "pass"
    assert gate.order_debit(market, context()) == 1000
    assert gate.order_debit(market, no_quote) is None
    stop_buy = order(leg(), purpose="exit", order_type="stop", stop_price=105)
    assert gate.order_debit(stop_buy, context()) == 1050
    assert gate.order_debit(DEBIT_SPREAD, context()) == 600
    assert gate.order_debit(CREDIT_SPREAD, context()) == 0


def test_premium_at_risk() -> None:
    assert gate.premium_at_risk(LONG_CALL) == 1000
    assert gate.premium_at_risk(DEBIT_SPREAD) == 600
    assert gate.premium_at_risk(CREDIT_SPREAD) == 1400
    assert gate.premium_at_risk(order(leg("sell", option=PUT))) == 0
    ratio = order(
        leg(option=CALL), leg("sell", option=FAR_CALL, ratio=2), limit_price=1
    )
    assert gate.premium_at_risk(ratio) is None
    assert (
        gate.premium_at_risk(LONG_CALL.model_copy(update={"limit_price": None})) is None
    )


def test_max_loss() -> None:
    assert gate.max_loss(order()) == 1000
    assert gate.max_loss(LONG_CALL) == 1000
    assert gate.max_loss(SHORT) is None
    assert gate.max_loss(EXIT) is None
    assert gate.max_loss(order().model_copy(update={"limit_price": None})) is None


def test_option_premium_is_capped_per_trade_and_in_total() -> None:
    check = gate.check_options_size
    assert status(check, order(), context()) == "pass"
    assert status(check, LONG_CALL, context()) == "pass"
    four = order(leg(option=CALL), quantity=4, limit_price=5)
    assert status(check, four, context()) == "warn"
    assert status(check, four.model_copy(update={"quantity": 5}), context()) == "fail"
    held = position(20, CALL, price="5", cost_basis="9500")
    short_leg = position(-20, FAR_CALL, price="2", cost_basis="-4000")
    assert status(check, LONG_CALL, context(held, short_leg)) == "fail"
    ratio = order(
        leg(option=CALL), leg("sell", option=FAR_CALL, ratio=2), limit_price=1
    )
    assert status(check, ratio, context()) == "fail"
    assert status(check, LONG_CALL, context(equity=0)) == "fail"


def test_shorts_need_alpaca_a_locate_and_a_stop() -> None:
    check = gate.check_shorts
    ctx = context(borrow=BORROW)
    assert status(check, order(), ctx) == "pass"
    assert status(check, SHORT, ctx) == "warn"
    assert status(check, SHORT.model_copy(update={"quantity": 30}), ctx) == "pass"
    assert status(check, SHORT, context()) == "fail"
    hard = {"ACME": Borrow(shortable=True, easy_to_borrow=False)}
    assert status(check, SHORT, context(borrow=hard)) == "fail"
    assert (
        status(check, SHORT.model_copy(update={"attached_stop": None}), ctx) == "fail"
    )
    no_alpaca = LIVE.model_copy(update={"accounts": {"robinhood": "qf-rh-agentic"}})
    assert status(check, SHORT, context(borrow=BORROW, limits=no_alpaca)) == "fail"


def test_shorts_are_capped_per_name_and_gross() -> None:
    check = gate.check_shorts
    in_name = context(position(-20), position(50), borrow=BORROW)
    assert status(check, SHORT, in_name) == "fail"
    elsewhere = context(
        position(-220, underlying="OTHER"), position(-10, CALL), borrow=BORROW
    )
    assert status(check, SHORT, elsewhere) == "fail"


def test_margin_caps_gross_exposure_and_keeps_a_cushion() -> None:
    check = gate.check_margin
    assert status(check, order(), context()) == "pass"
    assert status(check, EXIT, context(HELD)) == "pass"
    assert status(check, order(underlying="OTHER"), context()) == "fail"
    assert status(check, order(), context(equity=0)) == "fail"
    assert status(check, order(), context(position(1300))) == "warn"
    assert status(check, order(), context(position(-1500))) == "fail"
    assert status(check, order(), context(maintenance_requirement=90_000)) == "fail"
    free = LIMITS.model_copy(
        update={
            "margin": LIMITS.margin.model_copy(
                update={"assumed_maintenance_rate_pct": Decimal(0)}
            )
        }
    )
    assert status(check, order(), context(limits=free)) == "pass"


def test_crypto_is_spot_only_and_capped() -> None:
    check = gate.check_crypto
    buy = order(
        leg(asset_class="crypto"),
        underlying="BTC/USD",
        quantity="0.2",
        limit_price=50_000,
    )
    assert status(check, order(), context()) == "pass"
    assert status(check, buy, context()) == "pass"
    held = (
        position(1, underlying="BTC/USD", asset_class="crypto", price="50000"),
        position(10),
    )
    assert status(check, buy, context(*held)) == "fail"
    sell = order(leg("sell", asset_class="crypto"), underlying="BTC/USD")
    assert status(check, sell, context()) == "fail"
    assert (
        status(check, buy.model_copy(update={"limit_price": None}), context()) == "fail"
    )


def test_order_types() -> None:
    check = gate.check_order_type
    ctx = context(HELD)
    assert status(check, order(), ctx) == "pass"
    assert status(check, order(limit_price=101), ctx) == "pass"
    assert status(check, order(limit_price="101.5"), ctx) == "fail"
    assert status(check, order(underlying="OTHER"), ctx) == "fail"
    assert status(check, DEBIT_SPREAD, ctx) == "pass"
    stop = order(leg("sell"), purpose="exit", order_type="stop", stop_price=90)
    assert status(check, stop, ctx) == "pass"
    entry_stop = stop.model_copy(update={"purpose": "entry"})
    assert status(check, entry_stop, ctx) == "fail"
    market = stop.model_copy(update={"order_type": "market", "stop_price": None})
    assert status(check, market, ctx) == "fail"
    flatten = market.model_copy(update={"purpose": "flatten"})
    assert status(check, flatten, ctx) == "pass"
    flat = DEBIT_SPREAD.model_copy(
        update={"legs": (leg(option=CALL), leg("sell", option=CALL))}
    )
    assert status(check, flat, ctx) == "fail"


def test_position_size_counts_stock_and_option_delta_together() -> None:
    check = gate.check_position_size
    assert status(check, order(), context()) == "pass"
    assert status(check, order(quantity=90), context()) == "warn"
    assert status(check, order(quantity=101), context()) == "fail"
    assert status(check, order(), context(position(95))) == "fail"
    with_calls = position(10, CALL, price="5", delta="0.5")
    assert status(check, order(quantity=60), context(with_calls)) == "fail"
    half_delta = position(1, CALL, price="5", delta="0.5")
    assert status(check, order(quantity=1), context(half_delta)) == "pass"
    assert status(check, order(quantity=1), context(position(1, CALL))) == "fail"
    assert status(check, order(quantity=1), context(position(-1, PUT))) == "fail"
    assert status(check, order(quantity=1), context(position(1, PUT))) == "pass"
    assert status(check, EXIT, context(position(500))) == "pass"
    assert status(check, order(underlying="OTHER"), context()) == "fail"
    assert status(check, LONG_CALL, context()) == "warn"
    assert status(check, DEBIT_SPREAD, context()) == "pass"
    quotes = QUOTES | {key(CALL): quote("5")}
    assert status(check, LONG_CALL, context(quotes=quotes)) == "fail"
    quotes = {"ACME": quote("100")}
    assert status(check, LONG_CALL, context(quotes=quotes)) == "fail"


def test_losses_block_new_risk_but_not_exits() -> None:
    for check, base in [
        (gate.check_daily_loss, "day_start_equity"),
        (gate.check_drawdown, "peak_equity"),
    ]:
        limit = 2 if base == "day_start_equity" else 10
        inside = context(**{base: 100_000}, equity=100_000 - limit * 1000 + 1)
        outside = context(HELD, **{base: 100_000}, equity=100_000 - limit * 1000)
        assert status(check, order(), inside) == "pass"
        assert status(check, order(), outside) == "fail"
        assert status(check, EXIT, outside) == "pass"
        assert status(check, order(), context(**{base: 0})) == "fail"


def test_order_budget_by_lane() -> None:
    check = gate.check_order_budget
    assert status(check, order(), context(orders_today=9)) == "pass"
    assert status(check, order(), context(orders_today=10)) == "fail"
    assert status(check, EXIT, context(HELD, orders_today=10)) == "pass"
    runner = order(source="runner")
    assert status(check, runner, context(orders_today=1)) == "pass"
    assert status(check, runner, context(orders_today=2)) == "fail"
    assert status(check, runner, context(strategy=None)) == "fail"


def test_a_fourth_day_trade_is_refused() -> None:
    check = gate.check_day_trades
    opened_today = position(10, opened_on=TODAY)
    used = {"alpaca": 3}
    assert status(check, EXIT, context(opened_today, day_trades_5d={"alpaca": 2})) == (
        "pass"
    )
    assert status(check, EXIT, context(opened_today, day_trades_5d=used)) == "fail"
    assert status(check, EXIT, context(HELD, day_trades_5d=used)) == "pass"
    assert status(check, order(), context(day_trades_5d=used)) == "warn"
    flatten = EXIT.model_copy(update={"purpose": "flatten"})
    assert status(check, flatten, context(opened_today, day_trades_5d=used)) == "pass"
    assert status(check, EXIT, context(day_trades_5d=used)) == "pass"
    exempt = LIMITS.model_copy(
        update={
            "day_trades": LIMITS.day_trades.model_copy(
                update={"exempt_brokers": frozenset({"alpaca"})}
            )
        }
    )
    ctx = context(opened_today, day_trades_5d=used, limits=exempt)
    assert status(check, EXIT, ctx) == "pass"


def test_stale_or_missing_data_fails() -> None:
    check = gate.check_freshness
    assert status(check, LONG_CALL, context()) == "pass"
    assert status(check, order(underlying="OTHER"), context()) == "fail"
    assert status(check, order(), context(quotes={"ACME": quote("100", age=901)})) == (
        "fail"
    )
    assert status(check, order(), context(quotes={"ACME": quote("100", age=-6)})) == (
        "fail"
    )
    runner = order(source="runner")
    assert status(check, runner, context()) == "fail"
    assert status(check, runner, context(quotes={"ACME": quote("100", age=4)})) == (
        "pass"
    )
    assert status(check, order(), context(regime=None)) == "fail"
    old = Regime(state="calm", as_of=NOW - timedelta(days=2))
    assert status(check, order(), context(regime=old)) == "fail"
    assert status(check, EXIT, context(HELD, regime=None)) == "pass"
    flatten = EXIT.model_copy(update={"purpose": "flatten"})
    assert status(check, flatten, context(quotes={})) == "pass"


def test_wash_sales() -> None:
    check = gate.check_wash_sale
    recent = (LossSale(underlying="ACME", sold_on=TODAY - timedelta(days=30)),)
    ctx = context(loss_sales=recent)
    assert status(check, order(), context()) == "pass"
    assert status(check, order(), ctx) == "fail"
    assert status(check, LONG_CALL, ctx) == "fail"
    assert status(check, order(leg("sell", option=PUT)), ctx) == "fail"
    assert status(check, order(leg(option=PUT)), ctx) == "pass"
    assert status(check, SHORT, ctx) == "pass"
    assert status(check, EXIT, ctx) == "pass"
    older = (LossSale(underlying="ACME", sold_on=TODAY - timedelta(days=31)),)
    assert status(check, order(), context(loss_sales=older)) == "pass"
    other = (LossSale(underlying="OTHER", sold_on=TODAY),)
    assert status(check, order(), context(loss_sales=other)) == "pass"
    advisory = LIMITS.model_copy(
        update={"wash_sale": LIMITS.wash_sale.model_copy(update={"advisory": True})}
    )
    assert status(check, order(), context(loss_sales=recent, limits=advisory)) == "warn"


def test_no_new_long_risk_in_a_stressed_regime() -> None:
    check = gate.check_regime
    stressed = Regime(state="stressed", as_of=NOW)
    assert status(check, order(), context()) == "pass"
    assert status(check, order(), context(regime=stressed)) == "fail"
    assert status(check, order(), context(regime=stressed, strategy=None)) == "fail"
    assert status(check, order(), context(regime=None)) == "fail"
    assert status(check, SHORT, context(regime=stressed)) == "pass"
    assert status(check, EXIT, context(regime=stressed)) == "pass"
    assert status(check, order(underlying="OTHER"), context()) == "fail"
    for_stress = STRATEGY.model_copy(update={"registered_for_stress": True})
    assert status(check, order(), context(regime=stressed, strategy=for_stress)) == (
        "pass"
    )


def test_expiry_uses_the_exchange_date() -> None:
    late = NOW.replace(hour=3)  # still the previous evening in New York
    assert gate.trading_date(context(now=late)) == TODAY - timedelta(days=1)
    assert EXPIRY > TODAY
