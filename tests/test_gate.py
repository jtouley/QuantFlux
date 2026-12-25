"""Each gate check, on both sides of its limit. Synthetic inputs only."""

import math
import random
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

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
from quantflux_exec.models import (
    Borrow,
    LossSale,
    OpenOrder,
    ReconciliationState,
    Regime,
    RiskLimits,
    StopOut,
    load_limits,
)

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
    assert len({check.name for check in checks}) == len(gate.CHECKS) == 23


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


def resting(quantity: int, order_id: str = "r-1", **fields) -> OpenOrder:
    """An open order at the broker, by the signed ACME quantity it has left."""
    defaults = {
        "broker": "alpaca",
        "broker_order_id": order_id,
        "remaining": {"ACME": Decimal(quantity)},
        "attached": False,
    }
    return OpenOrder(**(defaults | fields))


def test_resting_exits_count_against_what_an_exit_may_close() -> None:
    check = gate.check_closes_position

    def verdict(quantity: int, *orders: OpenOrder) -> str:
        an_exit = EXIT.model_copy(update={"quantity": Decimal(quantity)})
        return status(check, an_exit, context(HELD, open_orders=orders))

    assert verdict(10) == "pass"
    assert verdict(10, resting(-10)) == "fail"
    # Together they may close the position exactly, and not one share more.
    assert verdict(6, resting(-4)) == "pass"
    assert verdict(7, resting(-4)) == "fail"
    assert verdict(4, resting(-4, "r-1"), resting(-3, "r-2")) == "fail"
    assert verdict(3, resting(-4, "r-1"), resting(-3, "r-2")) == "pass"
    # The broker shrinks an entry's own stop with its position, so it is no rival.
    assert verdict(10, resting(-10, attached=True)) == "pass"
    # Orders that do not trade against this position are no rivals either.
    assert verdict(10, resting(10)) == "pass"
    assert verdict(10, resting(0, remaining={"OTHER": Decimal(-10)})) == "pass"
    assert verdict(10, resting(-10, broker="robinhood")) == "pass"

    two = context(HELD, open_orders=(resting(-6, "r-1"), resting(-4, "r-2")))
    detail = check(EXIT, two).detail
    assert "cancel r-1, r-2 first" in detail
    cover = order(leg("buy"), purpose="exit")
    short = context(position(-10), open_orders=(resting(1),))
    assert status(check, cover, short) == "fail"


def test_resting_exits_count_per_leg_of_a_spread() -> None:
    check = gate.check_closes_position
    spread = (position(2, CALL, price="5"), position(-2, FAR_CALL, price="2"))
    close_both = order(
        leg("sell", option=CALL),
        leg(option=FAR_CALL),
        purpose="exit",
        quantity=1,
        limit_price=-3,
    )

    def verdict(**remaining: int) -> str:
        left = {key(CALL): remaining["near"], key(FAR_CALL): remaining["far"]}
        ctx = context(*spread, open_orders=(resting(0, remaining=left),))
        return status(check, close_both, ctx)

    assert verdict(near=-1, far=1) == "pass"
    assert verdict(near=-2, far=1) == "fail"
    assert verdict(near=-1, far=2) == "fail"


def test_a_flatten_cancels_its_rivals_and_nothing_closes_blind() -> None:
    check = gate.check_closes_position
    flatten = EXIT.model_copy(update={"purpose": "flatten"})
    rivals = (resting(-10, "r-1"), resting(-10, "a-stop", attached=True))
    ctx = context(HELD, open_orders=rivals)
    assert status(check, flatten, ctx) == "pass"
    assert "cancels r-1 first" in check(flatten, ctx).detail
    assert [item.broker_order_id for item in gate.rivals(flatten, ctx)] == ["r-1"]
    assert status(check, flatten, context(position(5), open_orders=rivals)) == "fail"
    for closing in (EXIT, flatten):
        assert status(check, closing, context(HELD, open_orders=None)) == "fail"
        assert gate.rivals(closing, context(HELD, open_orders=None)) == ()
    assert status(check, order(), context(open_orders=None)) == "pass"


@pytest.mark.parametrize(
    ("side", "asset_class", "option"),
    [
        ("buy", "stock", None),
        ("sell", "stock", None),
        ("buy", "crypto", None),
        ("buy", "option", CALL),
    ],
)
def test_a_single_leg_order_has_no_ratio(side, asset_class, option) -> None:
    for ratio in ("0.1", "2"):
        single = leg(side, asset_class, option).model_copy(
            update={"ratio": Decimal(ratio)}
        )
        for purpose in ("entry", "exit"):
            with pytest.raises(ValidationError, match="quantity sets its size"):
                order(single, purpose=purpose)


def test_no_check_depends_on_how_a_spread_splits_quantity_and_ratio() -> None:
    def spread(quantity: str, ratio: str, sold: str, limit: str):
        legs = [
            leg(option=CALL).model_copy(update={"ratio": Decimal(ratio)}),
            leg("sell", option=FAR_CALL).model_copy(update={"ratio": Decimal(sold)}),
        ]
        return order(*legs, quantity=Decimal(quantity), limit_price=Decimal(limit))

    for held in ((), (position(2, CALL, price="5", cost_basis="1000", delta="0.5"),)):
        for equity in (100_000, 40_000, 20_000, 10_000):
            ctx = context(*held, equity=equity)
            plain = gate.run_gate(spread("4", "1", "1", "3"), ctx)
            for other in (
                spread("1", "4", "4", "12"),
                spread("8", "0.5", "0.5", "1.5"),
            ):
                assert gate.run_gate(other, ctx) == plain
                assert gate.max_loss(other) == 1200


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
    held_put = check(buy_stock, context(position(-2, PUT), cash=20_000))
    assert held_put.detail == "Short puts would exceed long puts and free cash"
    no_puts = check(buy_stock, context(cash=50))
    assert no_puts.status == "fail"
    assert no_puts.detail == "The order can cost more than the free cash"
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


def test_a_held_spread_counts_at_its_worst_loss() -> None:
    held = gate.held_premium
    far = date(2026, 6, 19)
    # Sold at 5, capped at 2, ten points wide: 1,000 less the 300 taken in.
    credit = (
        position(-8, PUT, cost_basis="-4000"),
        position(8, FAR_PUT, cost_basis="1600"),
    )
    assert held(context(*credit)) == 8 * 700
    # Above a tenth of equity with the order's 1,000; its longs cost 1,600.
    twelve = (
        position(-14, PUT, cost_basis="-7000"),
        position(14, FAR_PUT, cost_basis="2800"),
    )
    assert status(gate.check_options_size, LONG_CALL, context(*twelve)) == "fail"
    # An iron condor loses on one side only.
    calls = (
        position(-8, CALL, cost_basis="-4000"),
        position(8, FAR_CALL, cost_basis="1600"),
    )
    assert held(context(*credit, *calls)) == 8 * (1000 - 600)
    # A debit spread counts at what its long leg cost, never less.
    debit = (
        position(2, CALL, cost_basis="1000"),
        position(-2, FAR_CALL, cost_basis="-400"),
    )
    assert held(context(*debit)) == 1000
    # A short capped by a later expiry settles alone; the spare long stays apart.
    calendar = (
        position(-1, PUT, cost_basis="-500"),
        position(2, contract(90, "put", far), cost_basis="800"),
    )
    assert held(context(*calendar)) == (1000 + 400 - 500) + 400
    # Covered by shares or cash, a short option risks no premium.
    covered = position(-1, CALL, cost_basis="-500"), position(100)
    assert held(context(*covered)) == 0
    # The same option long at one broker and short at another is no position.
    flat = (
        position(1, CALL, cost_basis="500"),
        position(-1, CALL, cost_basis="-400", broker="robinhood"),
    )
    assert held(context(*flat)) == 0


def test_a_stop_moves_only_where_it_lowers_risk() -> None:
    check = gate.check_stop_move
    assert status(check, EXIT, context()) == "pass"

    def resting(quantity, price="95", **changes):
        fields = {"broker_order_id": "s", "instrument": "ACME", "quantity": quantity}
        stop = gate.RestingStop(**fields | {"stop_price": Decimal(price)} | changes)
        return {"moves": "s", "moved_stop": stop}

    def stop(price, side="sell", **fields):
        return order(
            leg(side), purpose="exit", order_type="stop", stop_price=price, **fields
        )

    long, short = resting(-10), resting(10, "105")
    for asked, there, expected in (
        (stop("97"), long, "pass"),
        (stop("95"), long, "fail"),
        (stop("94"), long, "fail"),
        (stop("100"), long, "fail"),  # the last price: it would trigger at once
        (stop("101"), long, "fail"),
        (stop("103", "buy"), short, "pass"),
        (stop("105", "buy"), short, "fail"),
        (stop("106", "buy"), short, "fail"),
        (stop("100", "buy"), short, "fail"),
        (stop("99", "buy"), short, "fail"),
        (stop("97", quantity=9), long, "fail"),
        (stop("97", quantity=11), long, "fail"),
        (stop("97", "buy"), long, "fail"),
        (EXIT, long, "fail"),
        (order(attached_stop=97), long, "fail"),
        (stop("97"), {"moves": "s"}, "fail"),
        (stop("97"), long | {"moves": "other"}, "fail"),
        (stop("97"), resting(-10, instrument="OTHER"), "fail"),
        (stop("97"), long | {"quotes": {}}, "fail"),
    ):
        assert status(check, asked, context(**there)) == expected, (asked, there)


def closing(side, quantity, option=None, **fields):
    return order(leg(side, option=option), quantity=quantity, **fields)


def failed(asked, ctx) -> set[str]:
    return {c.name for c in gate.run_gate(asked, ctx) if c.status == "fail"}


COVER = closing("buy", 100, purpose="exit", limit_price=400)
FLATTEN = closing("buy", 100, purpose="flatten", order_type="market")


@pytest.mark.parametrize("asked", [COVER, FLATTEN])
@pytest.mark.parametrize("cash", ["10500", "0", "-5000"])
def test_a_short_far_under_water_can_be_covered_whatever_the_cash(asked, cash) -> None:
    """Sold at 100, now 400: the cover costs 40,000."""
    book = {"cash": cash, "equity": cash, "quotes": QUOTES | {"ACME": quote("400")}}
    assert failed(asked, context(position(-100, price="400"), **book)) == set()
    # Larger than the short, or against nothing, it is still no close.
    for held in ((position(-99, price="400"),), ()):
        assert "closes_position" in failed(asked, context(*held, **book))
    entry = closing("buy", 100, limit_price=400)
    assert status(gate.check_options_defined_risk, entry, context(**book)) == "fail"


@pytest.mark.parametrize("asked", [COVER, FLATTEN])
def test_a_short_put_does_not_lock_in_a_short_stock(asked) -> None:
    """Without the put the net short is larger, so the put cannot go first."""
    short, put = position(-100, price="400"), position(-1, PUT, delta="-0.5")
    ctx = context(short, put, cash="12000", quotes=QUOTES | {"ACME": quote("400")})
    assert failed(asked, ctx) == set()
    # The put can be bought back too, and the person sees what that leaves.
    back = closing("buy", 1, PUT, purpose="flatten", order_type="market")
    assert failed(back, ctx) == set()
    found = gate.check_position_size(back, ctx)
    assert found.status == "warn"
    assert "Left: ACME. The most that can lose now: NO LIMIT" in found.detail
    assert found.detail.endswith("Close next: ACME")


def tight(*held, price="60", **quotes):
    """Little equity, so that any unhedged step is over the cap."""
    named = {key(option): seen for option, seen in quotes.pop("options", {}).items()}
    book = {"ACME": quote(price)} | named
    return context(*held, equity="1000", cash="0", quotes=book)


def test_stock_and_its_put_do_not_hold_each_other_in() -> None:
    held = position(100, price="60"), position(1, PUT, delta="-1")
    held += (position(5, underlying="OTHER"),)  # no part of what is told
    ctx = tight(*held, options={PUT: quote("40", "-1")})
    for purpose in ("exit", "flatten"):
        kind = {"order_type": "market"} if purpose == "flatten" else {"limit_price": 60}
        sale = closing("sell", 100, purpose=purpose, **kind)
        assert failed(sale, ctx) == set()
        found = gate.check_position_size(sale, ctx)
        assert found.status == "warn"
        assert f"Left: {key(PUT)}. The most that can lose now: 4000." in found.detail
        assert found.detail.endswith(f"Close next: {key(PUT)}")
    # The put first would bare the stock: still measured, with the way out named.
    first = closing("sell", 1, PUT, purpose="exit", limit_price=40)
    assert "position_size" in failed(first, ctx)
    assert "first close some of ACME" in gate.check_position_size(first, ctx).detail
    # And no entry is let through for it.
    assert "position_size" in failed(closing("sell", 200, limit_price=60), ctx)


def test_a_covered_call_is_closed_call_first() -> None:
    held = position(100, price="60"), position(-1, CALL, delta="0.9")
    ctx = tight(*held, options={CALL: quote("5", "0.9")})
    shares = closing("sell", 100, purpose="flatten", order_type="market")
    assert failed(shares, ctx) == {"options_defined_risk"}
    back = closing("buy", 1, CALL, purpose="exit", limit_price=5)
    assert failed(back, ctx) == set()
    detail = gate.check_position_size(back, ctx).detail
    assert "The most that can lose now: 6000. Close next: ACME" in detail


def test_what_is_left_is_told_as_it_is() -> None:
    call, far = position(-1, CALL, delta="0.5"), position(1, FAR_CALL, delta="0.2")
    put, low = position(-1, PUT, delta="-0.5"), position(1, FAR_PUT, delta="-0.2")
    seen = {FAR_CALL: quote("2", "0.2"), FAR_PUT: quote("1", "-0.2")}
    stock = position(1000, price="60")
    sale = closing("sell", 1000, purpose="flatten", order_type="market")

    def told(*left, options):
        ctx = tight(stock, *left, options=options)
        ctx = ctx.model_copy(update={"quotes": ctx.quotes | {"ACME": quote("60")}})
        return gate._over_the_cap(sale, Decimal(-1), gate._fail("x", "y"), ctx).detail

    # Two spreads of 10 wide, and what their bought sides are worth.
    assert "now: 2300." in told(call, far, put, low, options=seen)
    assert "now: 10000." in told(put, options={})
    assert f"NOT MEASURED: no quote for {key(FAR_CALL)}" in told(far, options={})
    assert "now: nothing." in told(options={})


def test_every_book_can_be_closed_in_some_order() -> None:
    """A small run of the search that found the books which could not."""
    rng = random.Random(7)
    options = [CALL, FAR_CALL, PUT, FAR_PUT]
    for _ in range(150):
        price = rng.choice([60, 95, 105, 160])
        seen = {"ACME": quote(str(price))}
        for option in options:
            worth = gate._intrinsic(option, Decimal(price)) + 2
            deep = "0.95" if worth > 10 else "0.4"
            side = "" if option.right == "call" else "-"
            seen[key(option)] = quote(str(worth), f"{side}{deep}")
        book = {None: rng.choice([0, 100, -100, 300, 37])}
        book |= {option: rng.choice([-3, -1, 0, 1, 3]) for option in options}
        equity = str(rng.choice([-1000, 1000, 20_000, 100_000]))
        start = dict(book)
        while any(book.values()):
            step = next_close(book, seen, equity, str(price))
            assert step, (start, book, price, equity)
            for option, quantity in step.items():
                book[option] += quantity


def next_close(book, seen, equity, price) -> dict | None:
    """The first close the gate lets through: one holding, in full or one of it, or
    all options at once."""
    held = [
        position(size, option, price=price)
        if option is None
        else position(size, option, delta=str(seen[key(option)].delta))
        for option, size in book.items()
        if size
    ]
    ctx = context(*held, equity=equity, cash=equity, quotes=seen)
    live = {option: abs(size) for option, size in book.items() if size}
    asked = [({option: size}, 1) for option, size in live.items()]
    asked += [({option: 1}, 1) for option in live]
    together = {option: size for option, size in live.items() if option}
    if len(together) > 1:
        units = math.gcd(*together.values())
        asked.append(({o: size // units for o, size in together.items()}, units))
    for sizes, units in asked:
        single = len(sizes) == 1
        legs = [
            leg("sell" if book[o] > 0 else "buy", option=o, ratio=1 if single else n)
            for o, n in sizes.items()
        ]
        quantity = next(iter(sizes.values())) if single else units
        close = order(*legs, quantity=quantity, purpose="flatten", order_type="market")
        if not failed(close, ctx):
            return {o: (-n if book[o] > 0 else n) * units for o, n in sizes.items()}
    return None


@pytest.mark.parametrize("quotes", [{}, {"ACME": quote("100")}])
def test_a_flatten_nobody_can_measure_passes_and_says_so(quotes) -> None:
    ctx = context(position(100), position(1, PUT), quotes=quotes)
    halted = quotes == {}
    for asked in (closing("sell", 1, PUT), closing("sell", 100)):
        if asked.legs[0].option is None and not halted:
            continue
        away = {"purpose": "flatten", "order_type": "market", "limit_price": None}
        flat = closing("sell", asked.quantity, asked.legs[0].option, **away)
        assert failed(flat, ctx) == set()
        assert "NOT MEASURED" in gate.check_position_size(flat, ctx).detail
        leave = closing("sell", asked.quantity, asked.legs[0].option, purpose="exit")
        assert "position_size" in failed(leave, ctx)


def test_a_cover_passes_whatever_hedges_it() -> None:
    hedged = position(-100), position(1, CALL, delta="0.9")
    ctx = context(*hedged, equity="1000", cash="0")
    for asked in (
        closing("buy", 100, purpose="exit"),
        closing("buy", 100, purpose="flatten", order_type="market"),
    ):
        assert failed(asked, ctx) == set()
    # A buy that opens stock is measured as ever.
    assert "position_size" in failed(closing("buy", 200), ctx)


def test_moving_a_stop_is_no_day_trade() -> None:
    held = position(10, opened_on=TODAY)
    ctx = context(held, day_trades_5d={"alpaca": 3})
    stop = closing("sell", 10, purpose="exit", order_type="stop", stop_price=97)
    assert status(gate.check_day_trades, stop, ctx) == "fail"
    moving = ctx.model_copy(update={"moves": "s"})
    assert status(gate.check_day_trades, stop, moving) == "pass"


def test_a_close_that_leaves_a_short_put_bare_still_needs_the_cash() -> None:
    check = gate.check_options_defined_risk
    pair = position(-1, PUT), position(1, FAR_PUT)
    sale = closing("sell", 1, FAR_PUT, purpose="exit", limit_price=1)
    assert status(check, sale, context(*pair, cash="9999")) == "fail"
    assert status(check, sale, context(*pair, cash="10000")) == "pass"


def test_a_short_call_dearer_than_the_cash_can_be_bought_back() -> None:
    back = closing("buy", 1, CALL, purpose="exit", limit_price=5)
    ctx = context(position(-1, CALL, delta="0.5"), cash="100")
    assert failed(back, ctx) == set()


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


def test_a_target_may_wait_far_from_the_price_and_only_on_its_better_side() -> None:
    check, ctx = gate.check_order_type, context(HELD)
    target = order(leg("sell"), purpose="exit", limit_price=150)
    assert status(check, target, ctx) == "pass"
    below = target.model_copy(update={"limit_price": Decimal(50)})
    assert status(check, below, ctx) == "fail"
    entry = target.model_copy(update={"purpose": "entry"})
    assert status(check, entry, ctx) == "fail"
    cover = order(leg("buy"), purpose="exit", limit_price=50)
    assert status(check, cover, ctx) == "pass"
    dear = cover.model_copy(update={"limit_price": Decimal(150)})
    assert status(check, dear, ctx) == "fail"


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


def test_a_close_stays_fresh_while_its_market_is_closed() -> None:
    check = gate.check_freshness
    days = 3 * 24 * 3600
    closed = NOW - timedelta(seconds=days)

    def judged(age: int, since) -> str:
        quotes = {"ACME": quote("100", age=age)}
        return status(check, order(), context(quotes=quotes, closed_since=since))

    assert judged(days, closed) == "pass"
    assert judged(days, None) == "fail"  # the market is open, or nobody knows
    assert judged(days + 1, closed) == "fail"  # from before the close
    longest = gate.LONGEST_CLOSURE_SECONDS
    assert judged(longest, NOW - timedelta(seconds=longest)) == "pass"
    assert judged(longest + 1, NOW - timedelta(seconds=longest + 1)) == "fail"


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


def ago(minutes: float) -> datetime:
    return NOW - timedelta(minutes=minutes)


SECOND = 1 / 60


def test_cooldown_ends_exactly_on_time() -> None:
    check = gate.check_cooldown
    exited = {"ACME": ago(10)}  # the wait in LIMITS is 10 minutes
    assert status(check, order(), context(last_exits=exited)) == "pass"
    just = {"ACME": ago(10 - SECOND)}
    assert status(check, order(), context(last_exits=just)) == "fail"
    assert "no new entry before 2026-03-04 15:00:01" in (
        check(order(), context(last_exits=just)).detail
    )
    ahead = {"ACME": ago(-1)}  # the broker's clock runs ahead of ours
    assert status(check, order(), context(last_exits=ahead)) == "fail"
    assert status(check, order(), context(last_exits={"OTHER": NOW})) == "pass"
    assert status(check, order(), context()) == "pass"


def test_cooldown_covers_every_entry_in_the_underlying_and_no_exit() -> None:
    check = gate.check_cooldown
    ctx = context(HELD, last_exits={"ACME": NOW})
    for entry in (order(), LONG_CALL, SHORT, CREDIT_SPREAD, order(source="runner")):
        assert status(check, entry, ctx) == "fail"
    flatten = EXIT.model_copy(update={"purpose": "flatten"})
    unreadable = context(HELD, last_exits=None)
    for closing in (EXIT, flatten):
        assert status(check, closing, ctx) == "pass"
        assert status(check, closing, unreadable) == "pass"
    assert status(check, order(), unreadable) == "fail"


def stop(minutes: float, realised: int | None = -50, name: str = "ACME") -> StopOut:
    value = None if realised is None else Decimal(realised)
    return StopOut(underlying=name, at=ago(minutes), realised=value)


def test_stoploss_guard_locks_after_n_losing_stop_outs() -> None:
    # LIMITS: 3 losing stop-outs within 60 minutes lock for 90 minutes.
    check = gate.check_stoploss_guard

    def verdict(*stops: StopOut) -> str:
        return status(check, order(), context(stop_outs=stops))

    assert verdict() == "pass"
    assert verdict(stop(5)) == "pass"
    assert verdict(stop(5), stop(6)) == "warn"
    assert verdict(stop(5), stop(6), stop(7)) == "fail"
    assert verdict(stop(5), stop(6), stop(7), stop(8)) == "fail"
    # Winning and break-even stop-outs do not count; an unknown result does.
    assert verdict(stop(5), stop(6), stop(7, realised=10)) == "warn"
    assert verdict(stop(5), stop(6), stop(7, realised=0)) == "warn"
    assert verdict(stop(5), stop(6), stop(7, realised=None)) == "fail"


def test_stoploss_guard_lookback_and_lock_boundaries() -> None:
    check = gate.check_stoploss_guard

    def verdict(*minutes: float) -> str:
        stops = tuple(stop(at) for at in minutes)
        return status(check, order(), context(stop_outs=stops))

    # The third is exactly 60 minutes after the first: outside the lookback.
    assert verdict(61, 31, 1) == "warn"
    assert verdict(61 - SECOND, 31, 1) == "fail"
    # The lock runs 90 minutes from the latest, longer than the lookback, so it
    # holds when every stop-out has left the window, and ends exactly on time.
    assert verdict(100, 95, 90 - SECOND) == "fail"
    assert verdict(100, 95, 90) == "pass"
    # A later stop-out that is not the third in a window adds no lock of its own.
    assert verdict(170, 165, 160, 1) == "pass"
    # Once a lock has ended, one more stop-out is counted from a clean window.
    assert verdict(160, 155, 150, 59, 58) == "warn"
    assert verdict(-1, 5, 6) == "fail"


def guard(**fields) -> RiskLimits:
    changed = LIMITS.stoploss_guard.model_copy(update=fields)
    return LIMITS.model_copy(update={"stoploss_guard": changed})


def test_stoploss_guard_counts_the_account_or_one_underlying() -> None:
    check = gate.check_stoploss_guard
    mixed = (stop(5), stop(6), stop(7, name="OTHER"))
    alone = guard(only_per_symbol=True)
    assert status(check, order(), context(stop_outs=mixed)) == "fail"
    assert status(check, order(), context(stop_outs=mixed, limits=alone)) == "warn"
    other = order(underlying="OTHER")
    assert status(check, other, context(stop_outs=mixed)) == "fail"
    assert status(check, other, context(stop_outs=mixed, limits=alone)) == "pass"
    same = (stop(5), stop(6), stop(7))
    assert status(check, LONG_CALL, context(stop_outs=same, limits=alone)) == "fail"
    assert status(check, other, context(stop_outs=same, limits=alone)) == "pass"
    one = guard(stop_outs=1, lock_minutes=5)
    assert status(check, order(), context(stop_outs=(stop(4),), limits=one)) == "fail"
    assert status(check, order(), context(stop_outs=(stop(5),), limits=one)) == "warn"
    assert status(check, order(), context(limits=one)) == "pass"


def test_stoploss_guard_never_holds_an_exit_and_fails_without_history() -> None:
    check = gate.check_stoploss_guard
    locked = context(HELD, stop_outs=(stop(1), stop(2), stop(3)))
    unreadable = context(HELD, stop_outs=None)
    assert status(check, order(), unreadable) == "fail"
    for closing in (EXIT, EXIT.model_copy(update={"purpose": "flatten"})):
        assert status(check, closing, locked) == "pass"
        assert status(check, closing, unreadable) == "pass"


def reconciled(
    hours: float | None = None, first: float | None = None, *waiting: str
) -> ReconciliationState:
    return ReconciliationState(
        unacknowledged=waiting,
        last_run_at=None if hours is None else NOW - timedelta(hours=hours),
        first_activity_at=None if first is None else NOW - timedelta(hours=first),
    )


def test_reconciliation_age_limits_entries() -> None:
    check = gate.check_reconciliation

    def verdict(state: ReconciliationState | None) -> str:
        return status(check, order(), context(reconciliation=state))

    second = 1 / 3600
    # Nothing sent yet, then never reconciled: the age runs from the first order.
    assert verdict(reconciled()) == "pass"
    assert verdict(reconciled(first=1)) == "pass"
    assert verdict(reconciled(first=30)) == "warn"
    assert verdict(reconciled(first=30 + second)) == "fail"
    # The last run counts once there is one. The limit is 30 hours, warned at 24.
    assert verdict(reconciled(24 - second, 500)) == "pass"
    assert verdict(reconciled(24, 500)) == "warn"
    assert verdict(reconciled(30, 500)) == "warn"
    assert verdict(reconciled(30 + second, 500)) == "fail"
    # A run dated after now is a wrong clock, not a fresh reconciliation.
    assert verdict(reconciled(-5 * second)) == "pass"
    assert verdict(reconciled(-6 * second)) == "fail"
    assert verdict(None) == "fail"


def test_unacknowledged_reconciliation_blocks_entries_only() -> None:
    check = gate.check_reconciliation
    waiting = context(HELD, reconciliation=reconciled(1, 2, "first-id", "second-id"))
    assert status(check, order(), waiting) == "fail"
    assert "first-id" in check(order(), waiting).detail
    unreadable = context(HELD, reconciliation=None)
    for closing in (EXIT, EXIT.model_copy(update={"purpose": "flatten"})):
        assert status(check, closing, waiting) == "pass"
        assert status(check, closing, unreadable) == "pass"


def test_the_template_loads_and_every_limit_is_required() -> None:
    template = Path(__file__).parents[1] / "config" / "risk.example.yaml"
    limits, _ = load_limits(template)
    assert limits.cooldown.minutes_after_exit == 1440
    for section in ("cooldown", "stoploss_guard", "reconciliation"):
        fields = limits.model_dump()
        del fields[section]
        with pytest.raises(ValidationError):
            RiskLimits.model_validate(fields)
        for name in getattr(limits, section).model_dump():
            fields = limits.model_dump()
            del fields[section][name]
            with pytest.raises(ValidationError):
                RiskLimits.model_validate(fields)


def test_expiry_uses_the_exchange_date() -> None:
    late = NOW.replace(hour=3)  # still the previous evening in New York
    assert gate.trading_date(context(now=late)) == TODAY - timedelta(days=1)
    assert EXPIRY > TODAY
