"""The simulator does with options what Alpaca does: expiry, exercise, assignment."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from exec_fixtures import (
    LIMITS,
    TODAY,
    Clock,
    contract,
    key,
    leg,
    move_price,
    order,
    place,
    quote,
    refusals,
)

from quantflux_exec import evidence, options
from quantflux_exec.broker import OrderRefused, SimBroker, SimHistory
from quantflux_exec.models import instrument_key
from quantflux_exec.reconcile import run_reconciliation

SOON = TODAY + timedelta(days=8)
CALL, FAR = contract(100, expiry=SOON), contract(110, expiry=SOON)
PUT, LOW = contract(100, "put", SOON), contract(90, "put", SOON)
CHAIN = {CALL: ("5", "0.5"), FAR: ("2", "0.25"), PUT: ("4", "-0.5"), LOW: ("1", "-0.2")}


@pytest.fixture
def desk(world):
    gateway, broker, clock, regime, _ = world
    for option, (price, delta) in CHAIN.items():
        broker.market[key(option)] = quote(price, delta)
    room = {"position_max_per_underlying_pct": Decimal(60)}
    gateway.limits = LIMITS.model_copy(update=room)

    def go(*legs, price=None, quantity=1, purpose="entry"):
        kind = {"order_type": "market"} if purpose == "flatten" else {}
        kind |= {} if price is None else {"limit_price": price}
        asked = order(*legs, quantity=quantity, purpose=purpose, **kind)
        assert place(gateway, regime, asked).placed
        clock.now += timedelta(minutes=11)

    return gateway, broker, clock, go


def held(broker) -> dict[str, Decimal]:
    return {name: item.quantity for name, item in broker.holdings.items()}


def expire_at(desk, price: str) -> None:
    """The stock ends at a price on the last day, and the next day begins."""
    gateway, broker, clock, _ = desk
    move_price(broker, price)
    clock.now += timedelta(days=9)
    gateway.portfolio()


def clean(gateway, broker, clock) -> bool:
    _, result = run_reconciliation(gateway.ledger, {"alpaca": broker}, clock(), clock)
    return result.findings == ()


@pytest.mark.parametrize(
    ("ends", "left", "cash"),
    [
        ("100", {}, 99_500),  # not a cent in the money
        ("100.01", {"ACME": 100}, 89_500),
        ("130", {"ACME": 100}, 89_500),
    ],
)
def test_a_bought_call_at_its_end(desk, ends, left, cash) -> None:
    gateway, broker, clock, go = desk
    go(leg("buy", option=CALL), price=5)
    expire_at(desk, ends)
    assert held(broker) == left
    assert broker.cash == cash
    assert broker.day_trades == []
    assert clean(gateway, broker, clock)


@pytest.mark.parametrize(
    ("ends", "cash"), [("95", 99_700), ("105", 100_200), ("130", 100_700)]
)
def test_a_call_spread_at_its_end(desk, ends, cash) -> None:
    """Bought at 3. Both legs in the money leave the ten between the strikes."""
    gateway, broker, clock, go = desk
    go(leg("buy", option=CALL), leg("sell", option=FAR), price=3)
    expire_at(desk, ends)
    expected = {"ACME": Decimal(100)} if ends == "105" else {}
    assert held(broker) == expected
    worth = sum(size * Decimal(ends) for size in held(broker).values())
    assert broker.cash + worth == cash
    assert clean(gateway, broker, clock)


def test_a_covered_call_at_its_end_sells_the_shares_at_the_strike(desk) -> None:
    gateway, broker, clock, go = desk
    go(leg("buy"), price=100, quantity=100)
    go(leg("sell", option=FAR), price=2)
    expire_at(desk, "125")
    assert held(broker) == {}
    assert broker.cash == 100_000 + 200 + 1_000
    assert broker.losses == []
    assert clean(gateway, broker, clock)


@pytest.mark.parametrize(("ends", "left"), [("95", {}), ("85", {"ACME": 100})])
def test_a_sold_put_at_its_end(desk, ends, left) -> None:
    gateway, broker, clock, go = desk
    go(leg("sell", option=LOW), price=1)
    expire_at(desk, ends)
    assert held(broker) == left
    assert broker.cash == 100_100 - (9_000 if left else 0)
    assert clean(gateway, broker, clock)


def test_what_would_end_short_is_closed_for_its_worth(desk) -> None:
    """Alpaca exercises nothing that would leave the account short the stock."""
    gateway, broker, clock, go = desk
    go(leg("buy", option=PUT), price=4)
    expire_at(desk, "80")
    assert held(broker) == {}
    assert broker.cash == 100_000 - 400 + 2_000
    assert clean(gateway, broker, clock)


def test_what_the_cash_cannot_pay_for_is_closed_for_its_worth(desk) -> None:
    gateway, broker, clock, go = desk
    go(leg("buy", option=CALL), price=5)
    broker.cash = Decimal(5_000)
    expire_at(desk, "130")
    assert held(broker) == {}
    assert broker.cash == 8_000


def test_an_early_assignment_of_a_spread_leaves_the_way_out(desk) -> None:
    gateway, broker, clock, go = desk
    go(leg("buy", option=CALL), leg("sell", option=FAR), price=3)
    broker.assign(key(FAR), Decimal(1))
    assert held(broker) == {key(CALL): 1, "ACME": -100}
    assert "YOU ARE SHORT 100 ACME" in gateway.portfolio_view().note
    go(leg("buy"), quantity=100, purpose="flatten")
    go(leg("sell", option=CALL), purpose="flatten")
    assert held(broker) == {}
    assert clean(gateway, broker, clock)
    with pytest.raises(ValueError, match="were not sold"):
        broker.assign(key(FAR), Decimal(1))


def test_a_part_of_a_covered_call_can_be_assigned(desk) -> None:
    gateway, broker, clock, go = desk
    gateway.limits = gateway.limits.model_copy(
        update={"position_max_per_underlying_pct": Decimal(90)}
    )
    go(leg("buy"), price=100, quantity=300)
    go(leg("sell", option=FAR), price=2, quantity=3)
    broker.assign(key(FAR), Decimal(1))
    assert held(broker) == {"ACME": 200, key(FAR): -2}
    assert clean(gateway, broker, clock)


def test_the_simulator_refuses_what_alpaca_does(desk) -> None:
    gateway, broker, _, _ = desk
    stop = order(
        leg("sell", option=CALL), purpose="exit", order_type="stop", stop_price=3
    )
    assert "stop orders on options" in broker.refusal(stop)
    assert broker.refusal(order(leg("buy", option=CALL), limit_price=5)) is None
    assert broker.refusal(order()) is None


# What options.py works out ----------------------------------------------------------


def test_symbols_go_there_and_back() -> None:
    for strike, right in (("100", "call"), ("7.5", "put"), ("1234.125", "call")):
        option = contract(1, right).model_copy(update={"strike": Decimal(strike)})
        symbol = options.occ("ACME", option)
        assert len(symbol) == len("ACME") + 15
        assert options.read_occ(symbol) == ("ACME", option)
        assert options.read_key(options.our_key(symbol)) == ("ACME", option)
        assert options.our_key(symbol) == instrument_key("ACME", option)
    for other in ("ACME", "ACME261340C00100000", "ACME260417C00000000", "BTC/USD"):
        assert options.read_occ(other) is None
        assert options.our_key(other) == other


@pytest.mark.parametrize(
    ("sizes", "owes"),
    [
        ({CALL: 1, FAR: -1}, 0),
        ({CALL: -1, FAR: 1}, 1000),
        ({PUT: -1, LOW: 1}, 1000),
        ({LOW: -1}, 9000),
        ({CALL: -1, FAR: 1, PUT: -1, LOW: 1}, 1000),  # one side at a time
        ({CALL: -1, FAR: 1, contract(100, "put"): -1}, 11000),  # two expiries add up
        ({CALL: 3, PUT: 2}, 0),
    ],
)
def test_the_most_a_set_of_options_can_come_to_owe(sizes, owes) -> None:
    book = {option: Decimal(size) for option, size in sizes.items()}
    assert options.worst_payout(book) == owes


def test_shares_cover_the_calls_that_would_cost_most() -> None:
    book = {CALL: Decimal(-1), FAR: Decimal(-1), LOW: Decimal(-1)}
    left = options.without_covered(book, Decimal(150))
    assert left == {CALL: 0, FAR: -1, LOW: -1}


def test_the_day_before_the_last_skips_the_weekend() -> None:
    thursday, friday = SOON, SOON + timedelta(days=1)
    assert options.next_weekday(friday) == friday + timedelta(days=3)
    assert options.next_weekday(friday + timedelta(days=1)).weekday() == 0
    assert options.next_weekday(thursday) == friday


# What a review proved ----------------------------------------------------------------


def refused(gateway, regime, *legs, **fields) -> set[str]:
    return refusals(gateway, regime, order(*legs, **fields))


def test_a_call_is_not_sold_on_shares_a_stop_would_sell(desk, world) -> None:
    gateway, broker, _, go = desk
    go(leg("buy"), price=100, quantity=100)
    stop = order(
        leg("sell"), purpose="exit", order_type="stop", stop_price=95, quantity=100
    )
    regime = world[3]
    assert place(gateway, regime, stop).placed
    sale = {"quantity": 1, "limit_price": 2}
    failed = refused(gateway, regime, leg("sell", option=FAR), **sale)
    assert "options_defined_risk" in failed
    with pytest.raises(OrderRefused, match="not free"):
        broker.submit(order(leg("sell", option=FAR), **sale), "x", TODAY)


def test_two_calls_are_not_sold_on_the_same_shares(desk, world) -> None:
    gateway, broker, _, go = desk
    go(leg("buy"), price=100, quantity=100)
    broker.market[key(FAR)] = quote("1.99", "0.25")
    go(leg("sell", option=FAR), price=2)  # rests: it is not worth two yet
    assert len(broker.open_orders) == 1
    again = {"quantity": 1, "limit_price": 2}
    failed = refused(gateway, world[3], leg("sell", option=FAR), **again)
    assert "options_defined_risk" in failed
    with pytest.raises(OrderRefused, match="not free"):
        broker.submit(order(leg("sell", option=FAR), **again), "x", TODAY)


def test_a_bought_call_covers_no_call_sold_by_itself(desk, world) -> None:
    gateway, broker, _, go = desk
    go(leg("buy", option=CALL), price=5)
    asked = order(leg("sell", option=FAR), quantity=1, limit_price=2)
    placed = place(gateway, world[3], asked)
    assert not placed.placed and "not free" in placed.reason


def test_the_person_reads_what_the_puts_left_behind_can_lose(desk, world) -> None:
    gateway, broker, _, go = desk
    gateway.limits = wide(90)
    go(leg("buy"), price=100, quantity=300)
    go(leg("buy", option=PUT), price=4, quantity=3)
    gateway.limits = LIMITS
    broker.market[key(PUT)] = quote("4", "-0.6")
    flat = order(leg("sell"), purpose="flatten", order_type="market", quantity=300)
    proposal = gateway.propose(flat, "t", [world[3]], "p")
    text = gateway.confirmation_text(gateway.check(proposal))
    assert "The most that can lose now: 1200." in text


def wide(percent: int):
    room = {"position_max_per_underlying_pct": Decimal(percent)}
    more = LIMITS.order.model_copy(update={"llm_orders_per_day": 50})
    return LIMITS.model_copy(update=room | {"order": more})


def test_a_book_of_many_options_can_still_be_confirmed(desk, world) -> None:
    gateway, broker, clock, _ = desk
    gateway.limits = wide(90)
    assert place(gateway, world[3], order(quantity=400)).placed
    clock.now += timedelta(minutes=11)
    for strike in range(80, 90):
        put = contract(strike, "put", SOON)
        broker.market[key(put)] = quote("1", "-0.9")
        bought = order(leg("buy", option=put), quantity=1, limit_price=1)
        assert place(gateway, world[3], bought).placed
    gateway.limits = wide(1)
    flat = order(leg("sell"), purpose="flatten", order_type="market", quantity=400)
    report = gateway.check(gateway.propose(flat, "t", [world[3]], "p"))
    assert report.passed
    assert "and 6 more" in gateway.confirmation_text(report)


def test_an_order_for_an_option_ends_with_the_day(desk) -> None:
    gateway, broker, clock, go = desk
    broker.market[key(CALL)] = quote("5.02", "0.5")
    go(leg("buy", option=CALL), price=5)
    assert len(broker.open_orders) == 1
    clock.now += timedelta(days=1)
    broker.set_quote(key(CALL), quote("4", "0.5"), TODAY)
    assert broker.open_orders == {} and broker.holdings == {}


def test_expiry_reaches_the_history_file(tmp_path) -> None:
    clock = Clock()
    seen = {"ACME": quote("100"), key(CALL): quote("5", "0.5")}
    broker = SimBroker(Decimal(9_000), seen, clock=clock, history_dir=tmp_path)
    bought = order(leg("buy", option=CALL), quantity=1, limit_price=5)
    broker.submit(bought, "one", TODAY)
    clock.now += timedelta(days=9)
    broker.book("qf-alpaca-paper", TODAY)
    (path,) = tmp_path.glob("sim-*.json")
    assert SimHistory.read(path).fills == broker.executions()
    assert broker.executions()[-1].event == "expiry"
    # What it was marked at is lost on the day it is gone, and the daily limit sees it.
    assert broker.day_start_equity - broker._equity() == 500


@pytest.mark.parametrize(("ends", "losses"), [("130", 0), ("103", 1)])
def test_an_exercise_is_a_loss_only_with_its_shares(desk, ends, losses) -> None:
    """What the call cost goes into the shares it brought: 105 each."""
    _, broker, _, go = desk
    go(leg("buy", option=CALL), price=5)
    expire_at(desk, ends)
    assert broker.losses == []
    assert broker.holdings["ACME"].cost_basis == 10_500
    flat = order(leg("sell"), quantity=100, purpose="flatten", order_type="market")
    broker.submit(flat, "flat", TODAY)
    assert len(broker.losses) == losses


def test_expiries_settle_in_the_order_of_their_days(world) -> None:
    """The money of the first day goes to what ends first, whatever its name."""
    _, _, clock, _, _ = world
    zed = contract(100, expiry=SOON - timedelta(days=1))
    seen = {
        "ACME": quote("130"),
        "ZED": quote("130"),
        key(CALL): quote("30", "1"),
        key(zed, "ZED"): quote("30", "1"),
    }
    broker = SimBroker(Decimal(16_000), seen, clock=clock)
    for name, option in (("ACME", CALL), ("ZED", zed)):
        bought = order(
            leg("buy", option=option), quantity=1, limit_price=30, underlying=name
        )
        broker.submit(bought, name, TODAY)
    clock.now += timedelta(days=9)
    broker.book("qf-alpaca-paper", TODAY)
    assert held(broker) == {"ZED": 100}


def test_a_stop_goes_with_the_shares_that_were_assigned_away(desk) -> None:
    _, broker, clock, go = desk
    go(leg("buy"), price=100, quantity=100)
    go(leg("sell", option=FAR), price=2)
    stop = order(
        leg("sell"), purpose="exit", order_type="stop", stop_price=95, quantity=100
    )
    broker.submit(stop, "stop", TODAY)
    broker.assign(key(FAR), Decimal(1))
    assert broker.open_orders == {}
    assert all(fill.filled_at <= clock.now for fill in broker.fills)


def test_terms_and_warnings_say_only_what_is_so(desk) -> None:
    _, broker, _, _ = desk
    sold = order(leg("sell", option=FAR), quantity=1, limit_price=2)
    assert any("before a dividend" in line for line in broker.terms(sold))
    assert broker.terms(order()) == ()
    short = {"ACME": Decimal(-100), key(FAR): Decimal(-1)}
    assert "YOU ARE SHORT" not in options.watch(short, TODAY)
    assert "NAKED CALLS: 1 on ACME" in options.watch(short, TODAY)
    # Friday before a holiday Monday: Tuesday is the next session.
    friday = date(2026, 5, 22)
    tuesday = {key(contract(100, expiry=date(2026, 5, 26))): Decimal(1)}
    assert "EXPIRES SOON" in options.watch(tuesday, friday)


def reading(at: datetime, cash: int) -> evidence.Reading:
    return evidence.Reading(
        at=at,
        by="reconcile",
        day=at.date(),
        equity=100_000,
        cash=cash,
        day_start_equity=100_000,
        maintenance_requirement=0,
        held={},
        without_stop=None,
        unexplained={},
    )


def moved_by_an_option(shares: int, price: int) -> evidence.Trade:
    return evidence.Trade(
        broker_order_id="option-1",
        instrument="ACME",
        quantity=Decimal(shares),
        price=Decimal(price),
        filled_at=datetime(2026, 3, 5, 21, 20, tzinfo=UTC),
        event="assignment" if shares < 0 else "exercise",
    )


@pytest.mark.parametrize("hour", [22, 47])
def test_cash_that_moves_before_or_after_an_event_shows_is_no_difference(hour) -> None:
    """Alpaca dates an exercise by its day and posts it later."""
    start = datetime(2026, 3, 4, 15, tzinfo=UTC)
    event = moved_by_an_option(-100, 110)
    at = start + timedelta(hours=hour)
    first = reading(start, Decimal(50_000))
    for cash, wrong in ((50_000, False), (61_000, False), (55_000, True)):
        texts, _ = evidence._money((first, reading(at, Decimal(cash))), (event,))
        assert any("cash is not what" in text for text in texts) is wrong
    late = reading(start + timedelta(days=5), Decimal(50_000))
    assert evidence._money((first, late), (event,))[0]


def test_a_first_reading_of_the_same_day_may_hold_the_cash_already() -> None:
    first = datetime(2026, 3, 5, 16, tzinfo=UTC)
    late = first + timedelta(days=5)
    event = moved_by_an_option(-100, 110)
    for before, wrong in ((61_000, False), (50_000, False), (55_000, True)):
        readings = reading(first, Decimal(before)), reading(late, Decimal(61_000))
        assert bool(evidence._money(readings, (event,))[0]) is wrong


def test_a_spread_that_settles_at_once_is_no_loan() -> None:
    first = datetime(2026, 3, 4, 15, tzinfo=UTC)
    bought, sold = moved_by_an_option(100, 100), moved_by_an_option(-100, 110)
    later = sold.filled_at + timedelta(seconds=1)  # posted one after the other
    events = bought, sold.model_copy(update={"filled_at": later})
    readings = [
        reading(first + timedelta(days=days), Decimal(cash))
        for days, cash in ((0, 5000), (5, 6000))
    ]
    assert evidence._money(tuple(readings), events) == ([], Decimal(5000))


def test_very_many_events_of_one_evening_are_taken_together() -> None:
    first = datetime(2026, 3, 4, 15, tzinfo=UTC)
    events = tuple(moved_by_an_option(-100, 110) for _ in range(60))
    after = datetime(2026, 3, 6, 14, tzinfo=UTC)
    for cash in (50_000, 50_000 + 60 * 11_000):
        readings = reading(first, Decimal(50_000)), reading(after, Decimal(cash))
        assert evidence._money(readings, events)[0] == []


def test_a_put_that_waits_to_be_sold_holds_no_shares(desk) -> None:
    _, broker, clock, go = desk
    go(leg("buy"), price=100, quantity=100)
    go(leg("buy", option=PUT), price=4)
    waiting = order(leg("sell", option=PUT), quantity=1, limit_price=9, purpose="exit")
    broker.submit(waiting, "waits", clock().date())
    assert len(broker.open_orders) == 1
    covered = order(leg("sell", option=FAR), quantity=1, limit_price=2)
    assert broker.submit(covered, "covered", clock().date()).status == "filled"


def test_a_call_that_a_later_and_higher_one_caps_can_cost_the_width() -> None:
    later = contract(150, expiry=SOON + timedelta(days=28))
    assert options.worst_payout({CALL: Decimal(-1), later: Decimal(1)}) >= 5000
    # One that ends before the sold one caps nothing.
    sizes = {key(CALL): Decimal(1), key(later): Decimal(-1)}
    assert options.naked_calls(sizes) == {"ACME": 1}
    assert options.naked_calls(sizes | {"ACME": Decimal(100)}) == {}


def test_what_the_first_reading_held_is_settled_once() -> None:
    first = datetime(2026, 3, 5, 16, tzinfo=UTC)
    event = moved_by_an_option(-100, 110)
    readings = [
        reading(first + timedelta(days=days), Decimal(cash))
        for days, cash in ((0, 50_000), (3, 61_000), (10, 50_000))
    ]
    (text,) = evidence._money(tuple(readings), (event,))[0]
    assert "2026-03-15: the cash is not what" in text


def test_a_bought_call_caps_one_sold_call_and_is_worth_nothing_more() -> None:
    june = date(2026, 6, 19)
    near = {contract(100): Decimal(-1)}
    far = {contract(100, expiry=june): Decimal(-1)}
    far |= {contract(s, expiry=june): Decimal(1) for s in (90, 120)}
    for legs in (near | far, near | dict(reversed(far.items()))):
        assert options.worst_payout(legs) >= 1000


def test_cash_promised_to_an_option_is_not_there_for_another_entry(desk) -> None:
    """The gate leaves the width of a put spread to the broker, as at Alpaca."""
    _, broker, clock, _ = desk
    spread = order(
        leg("buy", option=LOW),
        leg("sell", option=PUT),
        limit_price=-3,
        quantity=2,
    )
    broker.cash = Decimal(1399)
    with pytest.raises(OrderRefused, match="does not cover the most"):
        broker.submit(spread, "short of a dollar", clock().date())
    broker.cash = Decimal(1400)
    assert broker.submit(spread, "covered", clock().date()).status == "filled"
    # 2,000 in the account now, and all of it can be owed.
    assert broker.cash == 2000
    for more in (order(quantity=1), order(leg("buy", option=FAR), limit_price=2)):
        with pytest.raises(OrderRefused, match="promised already"):
            broker.submit(more, "more", clock().date())


def test_cash_promised_to_a_stock_order_that_waits_is_not_there(desk) -> None:
    _, broker, clock, _ = desk
    legs = leg("buy", option=LOW), leg("sell", option=PUT)
    spread = order(*legs, limit_price=-3, quantity=1)
    broker.cash = Decimal(396 + 699)
    waits = broker.submit(order(quantity=4, limit_price=99), "waits", clock().date())
    assert waits.status == "open"
    with pytest.raises(OrderRefused, match="promised already"):
        broker.submit(spread, "short of a dollar", clock().date())
    broker.cash = Decimal(396 + 700)
    assert broker.submit(spread, "covered", clock().date()).status == "filled"
